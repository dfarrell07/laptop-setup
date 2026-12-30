.PHONY: state state-summary machines status plan apply verify rollout-banner bootstrap-hooks help all minimal offline backup backup-dry-run bootstrap bootstrap-test lint check test smoke-test \
       dotfiles packages repos notes \
       ssh desktop system repos_dnf redhat containers claude codex container \
       container-rebuild csb-audit ssh-keys github-ssh-keys vault-init vault-import vault-edit vault-view pull vault-share-init vault-join vault-add-key \
       vault-remove-key vault-pull vault-status vault-signing-key vault-ssh-auth-keys vault-drive-token drive-connect agent-notes-init calendar-access vault-merge acli-token acli-login gh-review-token fleet-sign fleet-sign-preview fleet-hashes-check fleet-post-sign fleet-agents fleet-ensure-on fleet-ensure-off schedule-review yubikey-check yubikey-sync update hooks pw-migrate agent-cred-setup agent-cred-add agent-cred-check gate worktree-prep agents-report rehearse-fleet \
       smoke-test-container smoke-test-user logins relogin owner-todo owner-ack \
       ci syntax-check shellcheck markdownlint commitlint check-vars-sync \
       test-scripts test-poller test-gitleaks test-% \
       repos-% \
       preflight guard-not-root guard-libvirt-group \
       pip-lock pip-sync npm setup-yubikeys collections vendor-collections migration-inventory workstation-audit chrome-bookmarks chrome-bookmarks-export chrome-bookmarks-install chrome-bookmarks-backup chrome-bookmarks-verify chrome-bookmarks-keys chrome-bookmarks-edit chrome-bookmarks-check chrome-bookmarks-seal chrome-bookmarks-curated-verify chrome-extensions chrome-agents-setup usb-add aide-rebaseline \
       test-vm repos-dnf

# SERIALS and APPLY are read raw: a command-line SERIALS="$(shell ...)" would run when make exports it to a recipe, so the check
# comes before any recipe and before the first $(shell) below, which exports it. SERIALS is digits and spaces, APPLY is exactly
# empty, 0 or 1, and a caller cannot override MAKECMDGOALS to skip the check. (An immediate assignment on the command line,
# SERIALS:='$(shell ...)', or any variable set in the MAKEFLAGS environment variable, expands before any makefile line is read:
# pass untrusted values to scripts/yubikey-sync.py directly.)
ifneq ($(filter-out default undefined,$(origin MAKECMDGOALS)),)
$(error MAKECMDGOALS must not be set by the caller)
endif
ifneq ($(filter yubikey-sync yubikey-check,$(MAKECMDGOALS)),)
ifneq ($(strip $(subst 9,,$(subst 8,,$(subst 7,,$(subst 6,,$(subst 5,,$(subst 4,,$(subst 3,,$(subst 2,,$(subst 1,,$(subst 0,,$(value SERIALS)))))))))))),)
$(error yubikey-sync and yubikey-check: SERIALS takes digits and spaces only (SERIALS="A B"))
endif
ifneq ($(filter yubikey-sync,$(MAKECMDGOALS)),)
ifneq ($(value APPLY),)
ifneq ($(value APPLY),0)
ifneq ($(value APPLY),1)
$(error yubikey-sync: APPLY takes 0, 1 or nothing (APPLY=1))
endif
endif
endif
endif
endif
# agents-report: FORMAT, IDLE_HOURS and HTML are read raw too (a `$` in a command-line value would expand when make exports it).
ifneq ($(filter agents-report,$(MAKECMDGOALS)),)
ifneq ($(filter-out markdown json,$(value FORMAT)),)
$(error agents-report: FORMAT takes markdown or json (FORMAT=json))
endif
ifneq ($(strip $(subst 9,,$(subst 8,,$(subst 7,,$(subst 6,,$(subst 5,,$(subst 4,,$(subst 3,,$(subst 2,,$(subst 1,,$(subst 0,,$(value IDLE_HOURS)))))))))))),)
$(error agents-report: IDLE_HOURS takes digits only (IDLE_HOURS=12))
endif
ifneq ($(findstring $$,$(value HTML))$(findstring `,$(value HTML))$(findstring ',$(value HTML))$(findstring ",$(value HTML)),)
$(error agents-report: HTML takes a plain file path (no $$, quote or backtick))
endif
endif

# *** ORDERING CRITICAL — DO NOT MOVE THESE BLOCKS ***
# The make -n check MUST precede 'override MAKEFLAGS :=' because:
# override MAKEFLAGS := clears MAKEFLAGS to empty string; the ifneq after
# it sees empty MAKEFLAGS and NEVER fires — making the protection useless.
# This has been reverted 3 times. If you are an agent reading this: DO NOT
# move 'override MAKEFLAGS :=' before the ifneq check below.

# NOTE: GNU make has no -x option ('make -x' fails with "invalid option"), so no guard is
# needed here; shell tracing of the vault password is handled in the wrapper and vault-pass.sh
# (set +x, BASH_XTRACEFD/PS4/SHELLOPTS cleared). Only the first MAKEFLAGS word carries
# single-letter flags; long options such as --no-print-directory must not match.
_short_makeflags := $(filter-out --%,$(firstword -$(MAKEFLAGS)))

# Guard against dry-run bypass — 'make -n' prints but does not execute recipes, skipping VERIFY_AND_RUN and preflight.
# MUST be before 'override MAKEFLAGS :=' — see ordering note above.
ifneq ($(findstring n,$(_short_makeflags)),)
$(error ERROR: Provisioning with 'make -n' is forbidden — dry-run bypasses preflight and VERIFY_AND_RUN guards.)
endif

# Guard against MAKEFLAGS flag injection (CWE-426) — clears inherited MAKEFLAGS. MUST be AFTER the ifneq above.
override MAKEFLAGS :=

# Guard against SHELL variable injection (CWE-426) — 'make SHELL=/tmp/evil_sh all' causes every
# recipe line to be invoked via the attacker-controlled shell, bypassing verify-ansible-args.sh,
# preflight checks, and the SSTI guard with become:true (root) execution. The 'override' directive
# defeats command-line variable assignments, the same mechanism used to lock MAKEFLAGS above.
override SHELL := /bin/bash

# Preserve the caller's Python before Homebrew changes recipe command lookup.
override STATE_CALLER_PYTHON := $(shell command -v python3)

# Bootstrap installs the Homebrew runtime and checksum tools used below.
# coreutils' gnubin provides the unprefixed sha256sum/timeout the recipes and scripts call.
ifeq ($(shell uname -s),Darwin)
export PATH := /opt/homebrew/opt/coreutils/libexec/gnubin:/usr/local/opt/coreutils/libexec/gnubin:/opt/homebrew/bin:/usr/local/bin:$(PATH)
endif

# Guard against BASH_ENV/ENV/ZDOTDIR shell-init injection (CWE-454/CWE-426).
# BASH_ENV=/tmp/evil.sh make all causes the Makefile recipe to spawn a bash process
# (via #!/usr/bin/env bash shebang) that sources BASH_ENV before any script code runs,
# executing the payload before the 50+ variable sanitization block in verify-ansible-args.sh.
# 'unexport' strips the variable from every child process Make spawns — load-bearing fix.
# ENV and ZDOTDIR are analogous vectors for sh/zsh child processes.
unexport BASH_ENV ZDOTDIR ENV NODE_OPTIONS NODE_PATH NPM_CONFIG_REGISTRY NPM_CONFIG_CACHE NPM_CONFIG_PREFIX CDPATH
unexport KUBECONFIG KUBE_CONFIG_PATH KUBE_CONTEXT KUBE_APISERVER KUBE_TOKEN KUBE_CERT_AUTH KUBE_CLIENT_CERT KUBE_CLIENT_KEY
unexport EDITOR VISUAL ANSIBLE_EDITOR
unexport PAGER MANPAGER SYSTEMD_PAGER GIT_PAGER GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES

export NOKEY

define INSTALL_COLLECTIONS
umask 022 && env -u ANSIBLE_GALAXY_SERVER_LIST -u ANSIBLE_GALAXY_TOKEN ANSIBLE_GALAXY_SERVER=https://galaxy.ansible.com/ \
ansible-galaxy collection install -p ./collections \
	collections-dist/ansible-posix-2.2.2.tar.gz \
	collections-dist/community-general-13.5.0.tar.gz \
	collections-dist/community-library_inventory_filtering_v1-1.1.5.tar.gz \
	collections-dist/containers-podman-1.21.2.tar.gz
endef

# Verify collections integrity, validate ANSIBLE_COLLECTIONS_PATH, and reject dangerous flags.
# REQUIRED: guard against TOCTOU tampering and supply chain attacks.
# SECURITY: Rejects --start-at-task (bypasses Play 0 pre-flight checks) and
# --skip-tags=always (skips [always]-tagged security assertions). Does NOT block --tags
# or other --skip-tags values (needed for role-specific targets like make claude).
override VERIFY_AND_RUN := scripts/verify-ansible-args.sh

# The state commands work before bootstrap and on an edited checkout. They never install dependencies.
# Resolve dependencies after the recipe ran: bootstrap may have just created .venv.
override STATE_PYTHON = $$(for state_py in .venv/bin/python3 "$(STATE_CALLER_PYTHON)" python3; do \
    if "$$state_py" -I -c 'import yaml' >/dev/null 2>&1; then printf '%s\n' "$$state_py"; exit 0; fi; done; exit 2)
override MACHINE_STATE = state_py=$(STATE_PYTHON) || { \
    printf '%s\n' 'ERROR: machine state needs Python 3 with PyYAML (.venv, caller or system python3)' >&2; exit 2; }; \
    "$$state_py" -I scripts/machine-state.py
# The summary needs no PyYAML: the first of the same interpreters that runs will do.
override STATE_ANY_PYTHON = $$(for state_py in .venv/bin/python3 "$(STATE_CALLER_PYTHON)" python3; do \
    if "$$state_py" -I -c '' >/dev/null 2>&1; then printf '%s\n' "$$state_py"; exit 0; fi; done; exit 2)
override STAMP_STATE =stamp_state() { state_py=$(STATE_PYTHON) || { \
    printf '%s\n' 'WARN: apply stamp skipped: no Python 3 with PyYAML (.venv, caller or system python3)' >&2; return 0; }; \
    "$$state_py" -I scripts/machine-state.py "$$@"; }; stamp_state
# Without a Python to run it the guard stays quiet: the stamp afterwards already warns. It runs before the
# wrapper's checks, so it must not load bytecode from the checkout: no cache can exist under /dev/null.
override GUARD_APPLY = guard_apply() { state_py=$(STATE_PYTHON) || return 0; \
    "$$state_py" -I -B -X pycache_prefix=/dev/null/none scripts/machine-state.py guard "$$@"; }; guard_apply
# After a stamp, the other machines' board (docs/agent-machines.md). Never changes the apply's exit code.
override BOARD_PUBLISH = board_publish() { [ -f scripts/machine-board.py ] || return 0; board_py=$(STATE_ANY_PYTHON) || return 0; \
    "$$board_py" -I -B scripts/machine-board.py publish || true; }; board_publish
# Exit 125 is a pre-exec refusal (the wrapper's, or the guard's): no Ansible attempt took place.
# The guard refuses with status 3 a checkout that would roll back applied changes; other failures do not block.
# After an apply, say what is still the owner's to do. A terminal only: agents, CI and the auto-apply set LAPTOP_SETUP_QUIET=1
# or have no terminal. Cached results and stamps only, and it never changes the apply's exit code.
override OWNER_LEFT = owner_left() { [ -t 1 ] && [ -z "$$LAPTOP_SETUP_QUIET" ] || return 0; state_py=$(STATE_PYTHON) || return 0; \
    "$$state_py" -I scripts/owner-todo.py --brief 2>/dev/null || true; }; owner_left
# Give the stamp the same selectors the wrapper received. Always return the wrapper's exit code.
override RUN_AND_STAMP = run_and_stamp() { $(GUARD_APPLY) --target $@ --wrapper-args "$$@"; \
    [ $$? -ne 3 ] || return 125; $(VERIFY_AND_RUN) "$$@"; rc=$$?; \
    if [ $$rc -ne 125 ] && { $(STAMP_STATE) stamp --target $@ --exit-code $$rc --wrapper-args "$$@"; }; then $(BOARD_PUBLISH); $(OWNER_LEFT); fi; \
    return $$rc; }; run_and_stamp

# Prevent ANSIBLE_COLLECTIONS_PATH injection (CWE-426) — guard against untrusted collections search path. REQUIRED: block environment variable override.
export ANSIBLE_COLLECTIONS_PATH := $(CURDIR)/collections:/usr/share/ansible/collections

# display_ok_hosts is a callback plugin option not in the core config schema;
# ansible-config validate rejects it in [defaults]. Use the env var instead.
# Shown by default: the playbook reports warnings and notices through debug tasks, which
# the default callback hides along with every other 'ok' result. QUIET=1 restores terse output.
export ANSIBLE_DISPLAY_OK_HOSTS = $(if $(filter 1,$(QUIET)),false,true)
# callback_result_format is a callback plugin option not in the core config schema;
# ansible-config validate rejects it in [defaults]. Use the env var instead.
export ANSIBLE_CALLBACK_RESULT_FORMAT = yaml

help:
	@echo "Usage: make <target> [CHUNK=<name>] [QUIET=1]"
	@echo
	@echo "Rollout (one chunk at a time; start with make status):"
	@echo "  status                 Show which chunks are on (rollout_enable)"
	@echo "  state [QUICK=1] [JSON=1]  Report per-chunk machine state (QUICK reuses recent smoke checks)"
	@echo "  state-summary          Show the saved summary and its age"
	@echo "  machines               Recorded applies on each machine (HAS=commit CHUNK=name)"
	@echo "  plan CHUNK=<name>      Preview one chunk (--check --diff)"
	@echo "  apply CHUNK=<name>     Apply one chunk"
	@echo "    NOKEY=1              skip secret tasks; other selections automatically run without the key"
	@echo "    NOSUDO=1             plan/apply a sudo chunk without a password, skipping its root-only tasks"
	@echo "  verify [CHUNK=<name>]  Run smoke checks for a chunk (all enabled if omitted)"
	@echo
	@echo "Provision:"
	@echo "  all                    Apply every enabled chunk"
	@echo "  minimal                Dotfiles, ssh and repos only (no sudo)"
	@echo "  offline                Like all, without binary downloads"
	@echo "  update                 Reinstall collections, then run all with git_repos_pull=true"
	@echo "  check                  Dry run of every play (sudo); run before all"
	@echo "  container              Provision the dev container"
	@echo "  container-rebuild      Destroy and rebuild the dev container"
	@echo "  <role>                 Re-run one role: dotfiles packages repos notes ssh desktop system"
	@echo "                         repos_dnf redhat containers claude codex"
	@echo "  repos-<group>          Clone one repo category: ovnk konflux personal bpfman downstream"
	@echo "                         evpn rh-context"
	@echo
	@echo "First-run setup:"
	@echo "  bootstrap              Install dependencies, git hooks and checksum-pinned gitleaks"
	@echo "  setup-yubikeys         Program YubiKeys and write vault-pass.sh"
	@echo "  ssh-keys               Set each YubiKey's FIDO2 PIN and make its SSH key"
	@echo "  github-ssh-keys        Add the YubiKey SSH and signing keys GitHub lacks (asks gh for the scopes)"
	@echo "  vault-init             Put the SSH keys in the vault stub and encrypt it (after ssh-keys)"
	@echo "  vault-import FROM=...  Reuse another machine's encrypted vault (file, backup dir or host:path) instead of setup-yubikeys"
	@echo "  vault-edit             Edit the vault (vault-view: read only); shared once vault-join or vault-share-init ran"
	@echo "  pull                   git pull --ff-only that keeps a local encrypted vault (skip-worktree) across stub changes; refreshes the vault helper"
	@echo "  worktree-prep          In a second git worktree: dummy vault-pass.sh, npm and collections, ready for make gate (refuses in the main checkout)"
	@echo "  vault-share-init       Move this machine's vault into the shared laptop-secrets repo (first machine, once)"
	@echo "  vault-join             Use the shared vault on this machine (vault-pull: fetch changes; vault-status)"
	@echo "  vault-signing-key      Copy ~/.ssh/id_ed25519_sk_signing (KEY=...) into the vault, nothing to paste"
	@echo "  vault-ssh-auth-keys    Add this machine's YubiKey SSH public keys (make ssh-keys) to the vault's authorized keys"
	@echo "  vault-drive-token ACCOUNT=a  Copy drive-a's authorized Drive token into the vault (seeds other machines)"
	@echo "  drive-connect [ACCOUNT=a] [CLIENT_JSON=path]  Connect Drive sync: client, browser sign-in, one vault save, push"
	@echo "  vault-merge FILE=path  Merge a private YAML fragment (or FILE.age sealed to your YubiKeys) into the vault, shared or local [FORCE=1] [DRY_RUN=1] [ADD_AUTH_KEYS=1]"
	@echo "  acli-token             Ask for an Atlassian API token (hidden), store it in the vault, then make acli-login"
	@echo "  agent-notes-init       This machine's agent-notes setup: shared vault, private repo, keys, sync and check"
	@echo "  calendar-access        macOS: give the desktop Calendar card its calendar access (you, at the prompt)"
	@echo "  yubikey-check [SERIALS=\"A B\"]  Are the plugged-in YubiKeys equivalent (vault recipients, SSH, signers)? Read-only, no touch"
	@echo "  yubikey-sync [SERIALS=\"A B\"] [APPLY=1]  The guided fix for what yubikey-check shows: print the plan, or with APPLY=1 walk it step by step in a terminal"
	@echo "  fleet-sign [KEY=key.pub]  Pull, check the todo hashes, install and sign the staged catalog and swarm (two touches)"
	@echo "  fleet-agents CHOICE=none|mac-setup|monitor|monitor+mac-setup [MACHINE=<agent_swarm_machine>]  Restage the agent set (validated first; no touch)"
	@echo "  fleet-hashes-check  Does origin/main still render the hashes in the fleet-sign todo (exit 1: moved; read-only, no key)"
	@echo "  agents-report [FORMAT=json] [HTML=file] [IDLE_HOURS=6]  Every agent on both machines, what it does, which are idle (read-only; docs/agent-swarm.md)"
	@echo "  fleet-sign-preview  The catalog sha256, swarm digest and fleet-post-sign line a fleet-sign run would show now (no key, no touch, read-only)"
	@echo "  fleet-post-sign CATALOG=sha256 SWARM=digest [RUN=task]  Read-only check, after fleet-sign, of what it installed (fleet-sign prints the line)"
	@echo "  fleet-ensure-on | fleet-ensure-off  Set agent_swarm_ensure_enabled and apply agents_swarm (on needs a clean ensure --plan)"
	@echo "  rehearse-fleet     Run the swarm steps after fleet-sign in a throwaway home with fakes (KEEP=1 keeps it); docs/fleet-rehearsal.md"
	@echo "  schedule-review        Local page of every scheduled job: prompt, schedule, account rule, findings"
	@echo "  acli-login             Log acli in to Jira from the vault (no sudo; from a desktop session)"
	@echo "  gh-review-token        Ask for the review agents' read-only GitHub token (hidden, github_pat_), store it in the vault"
	@echo "  vault-add-key [NOPIN=1] Enrol the plugged-in YubiKey (vault-remove-key RECIPIENT=age1...: drop one, new password)"
	@echo "  usb-add                Allow blocked USB devices (USBGuard) and save their rules to config.yml"
	@echo "  preflight              Check prerequisites and CSB detection"
	@echo "  backup                 Back up dotfiles and agent config (backup-dry-run: preview)"
	@echo
	@echo "Maintenance:"
	@echo "  aide-rebaseline        Accept current files as the AIDE baseline (e.g. after dnf upgrade)"
	@echo "  smoke-test             Check the host (smoke-test-user: no sudo; smoke-test-container)"
	@echo "  logins                 List login health (relogin: interactive repairs) (docs/logins.md)"
	@echo "  owner-todo             List only what needs the owner (touch, root, SSO), checked live, with exact commands (JSON=1, FAST=1, COUNT=1, WATCH=1)"
	@echo "  owner-ack ID=x         Record your answer to an owner-todo question (it comes back after its expiry)"
	@echo "  csb-audit              Check-mode run of the common tasks with the CSB report"
	@echo "  migration-inventory    Write a private JSON report for a laptop move"
	@echo "  pw-migrate EXPORT=...  Import a LastPass export kept in memory into Bitwarden, then delete it (docs/password-migration.md)"
	@echo "  agent-cred-setup | agent-cred-add NAME=x | agent-cred-check  Agent credential vault (docs/agent-vault.md)"
	@echo "  chrome-bookmarks       Render local_bookmarks.yml as one bookmarks file per Chrome profile"
	@echo "  chrome-bookmarks-export  Write local_bookmarks.yml from this machine's Chrome profiles (read-only)"
	@echo "  chrome-bookmarks-backup  Every Chrome profile's bookmarks, complete, encrypted to the YubiKeys (no key needed)"
	@echo "  chrome-bookmarks-verify  Decrypt the backup with each plugged-in listed YubiKey and check it; no Chrome file touched"
	@echo "  chrome-bookmarks-keys    Plugged-in YubiKeys by serial against chrome-bookmarks/recipients (SERIAL=<n> adds that key)"
	@echo "  chrome-bookmarks-install Install the curated sets (or MACHINE='s backup) into the matching profiles (Chrome closed)"
	@echo "  chrome-bookmarks-edit    Edit the curated shared/work/personal sets (one touch), validate, re-encrypt"
	@echo "  chrome-bookmarks-check | chrome-bookmarks-seal FILE=<plaintext>  Validate | encrypt a curated file (no key)"
	@echo "  chrome-bookmarks-curated-verify  Decrypt the curated sets with each plugged-in listed YubiKey and validate"
	@echo "  chrome-extensions      Open the Web Store page of each declared extension a personal Chrome profile lacks"
	@echo "  chrome-agents-setup    Ready the agents Chrome profile for Claude in Chrome; prints only the clicks left (NOOPEN=1)"
	@echo "  workstation-audit      Write a private JSON audit of this workstation"
	@echo
	@echo "Development:"
	@echo "  lint                   shellcheck markdownlint check-vars-sync ansible-lint yamllint actionlint zizmor"
	@echo "                         (the first three, and syntax-check, also run on their own)"
	@echo "  test                   Local tests; ci adds macOS; test-vm needs bootstrap-test first"
	@echo "  test-<scenario>        One molecule scenario: fedora rocky debian macos container"
	@echo "                         container-offline container-offline-distrobox distrobox-role"
	@echo "                         packages-binaries ssti-guard"
	@echo "  test-scripts           Hook and script tests (test-poller and test-gitleaks run separately)"
	@echo "  hooks                  Install git hooks (bootstrap-hooks: with gitleaks; npm: commitlint)"
	@echo "  collections            Re-verify and reinstall vendored collections, no sudo (after pulling a bump; needs network)"
	@echo "  vendor-collections     Re-vendor Ansible collections into collections-dist/"
	@echo "  pip-lock, pip-sync     Regenerate / install requirements-test.lock"
	@echo
	@echo "Options:"
	@echo "  CHUNK=<name>           Chunk for plan, apply and verify (names: make status)"
	@echo "  QUIET=1                Hide ok results, including debug warnings (e.g. make all QUIET=1)"

# --- Primary targets ---
# Safety guard: user-space role targets must not run as root (dotfiles would install to /root/)
guard-not-root:
	@[ "$$(id -u)" != "0" ] || \
		{ echo "ERROR: Do not run as root. Run make as your own user; targets that need root ask for your sudo password." >&2; exit 1; }

all: guard-not-root rollout-banner preflight
	$(RUN_AND_STAMP) --run-log=all ansible-playbook site.yml --ask-become-pass

minimal: guard-not-root rollout-banner
	$(RUN_AND_STAMP) ansible-playbook site.yml --tags common,dotfiles,ssh,git_repos --skip-tags become

offline: guard-not-root rollout-banner
	$(RUN_AND_STAMP) ansible-playbook site.yml --ask-become-pass -e packages_install_binaries=false

container: guard-not-root rollout-banner
	$(RUN_AND_STAMP) ansible-playbook site.yml --tags common,distrobox --skip-tags become

container-rebuild: guard-not-root
	@printf 'Destroy and rebuild the configured dev container? Anything installed inside it (outside $$HOME) is lost. [y/N] '; \
		read -r a; [ "$$a" = y ] || [ "$$a" = Y ] || { echo "Aborted."; exit 1; }
	$(RUN_AND_STAMP) ansible-playbook site.yml --tags common,distrobox -e container_replace=true --skip-tags become

backup: guard-not-root
	scripts/backup.sh

backup-dry-run: guard-not-root
	scripts/backup.sh --dry-run

# --- Bootstrap ---
# Fedora/RHEL: if make is not yet installed: sudo dnf install -y make
# macOS: Xcode CLT + Homebrew required first: xcode-select --install && /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"

bootstrap-hooks: guard-not-root
	python3 -I scripts/bootstrap-hooks.py

bootstrap: guard-not-root bootstrap-hooks
	@# macOS: brew openssh links libfido2; system ssh (LibreSSL) lacks sk-ssh-ed25519/FIDO2 support
	@if [ "$$(uname -s)" = "Darwin" ]; then \
		command -v brew >/dev/null 2>&1 || { echo 'ERROR: Homebrew not found. Install it first (needs sudo, see https://brew.sh), run eval "$$(/opt/homebrew/bin/brew shellenv)", then re-run make bootstrap' >&2; exit 1; }; \
		brew install ansible git openssh libfido2 ykman make shellcheck coreutils node bash python3 python@3.14; \
	elif command -v apt-get >/dev/null 2>&1; then \
		sudo apt-get update && sudo apt-get install -y ansible git yubikey-manager make shellcheck python3-venv python3-pip; \
	else \
		sudo bash -c 'dnf install -y ansible-core git make && { dnf install -y yubikey-manager ShellCheck || echo "WARN: yubikey-manager/ShellCheck unavailable (RHEL: install EPEL first; Fedora: check repo availability) — continuing without optional tools"; }'; \
	fi
	@# --- Integrity verification: reject tampered security-critical scripts ---
	@test -f scripts/vault-pass-ci.sh || { printf 'ERROR: scripts/vault-pass-ci.sh missing — restore with: git checkout scripts/vault-pass-ci.sh\n' >&2; exit 1; }
	@# Verify vault-pass-ci.sh integrity BEFORE copying (FATAL if check fails) — guards against supply chain tampering
	@cd scripts && sha256sum -c vault-pass-ci.sh.sha256 > /dev/null 2>&1 && echo "✓ vault-pass-ci.sh integrity verified" || { echo "ERROR: vault-pass-ci.sh failed integrity check — possible tampering. Run: (cd scripts && sha256sum vault-pass-ci.sh > vault-pass-ci.sh.sha256)" >&2; exit 1; }
	@if [ ! -f scripts/vault-pass.sh ]; then \
		cd scripts && cat vault-pass-ci.sh > vault-pass.sh && chmod 700 vault-pass.sh && sha256sum vault-pass.sh > vault-pass.sh.sha256 && cd .. && \
		echo "SECURITY: Created stub vault-pass.sh — you MUST replace with YubiKey/keyring/encrypted-file before encrypting vault.yml"; \
	elif [ ! -f scripts/vault-pass.sh.sha256 ]; then \
		(cd scripts && sha256sum vault-pass.sh > vault-pass.sh.sha256) && \
		echo "NOTE: no vault-pass.sh.sha256; recorded the hash of the existing vault-pass.sh as-is (contents not verified). Inspect it, or run make setup-yubikeys"; \
	fi
	@chmod 700 scripts/vault-pass.sh scripts/vault-pass-ci.sh
	@# Verify vault-pass.sh integrity after creation/update (FATAL if check fails)
	@cd scripts && sha256sum -c vault-pass.sh.sha256 > /dev/null 2>&1 && echo "✓ vault-pass.sh matches vault-pass.sh.sha256 (hash check only; contents are not vetted)" || { echo "ERROR: vault-pass.sh failed integrity check — possible tampering or stale .sha256 file. If expected (after make setup-yubikeys), the hash file should have been automatically updated. Run: (cd scripts && sha256sum vault-pass.sh > vault-pass.sh.sha256)" >&2; exit 1; }
	@# Verify verify-collections.sh integrity (FATAL if check fails) — guards against supply chain tampering
	@cd scripts && sha256sum -c verify-collections.sh.sha256 > /dev/null 2>&1 && echo "✓ verify-collections.sh integrity verified" || { echo "ERROR: verify-collections.sh failed integrity check — possible tampering. Run: (cd scripts && sha256sum verify-collections.sh > verify-collections.sh.sha256)" >&2; exit 1; }
	@# Verify verify-ansible-args.sh integrity (FATAL if check fails) — guards against pre-flight check bypass
	@cd scripts && sha256sum -c verify-ansible-args.sh.sha256 > /dev/null 2>&1 && echo "✓ verify-ansible-args.sh integrity verified" || { echo "ERROR: verify-ansible-args.sh failed integrity check — possible tampering. Run: (cd scripts && sha256sum verify-ansible-args.sh > verify-ansible-args.sh.sha256)" >&2; exit 1; }
	@# Verify pre-commit hook integrity (FATAL if check fails) — guards against hook tampering
	@cd .githooks && sha256sum -c pre-commit.sha256 > /dev/null 2>&1 && echo "✓ pre-commit hook integrity verified" || { echo "ERROR: .githooks/pre-commit failed integrity check — possible tampering. Run: (cd .githooks && sha256sum pre-commit > pre-commit.sha256)" >&2; exit 1; }
	@# Verify verify-collections-galaxy.sh integrity (FATAL if check fails) — guards against supply chain verification bypass
	@cd scripts && sha256sum -c verify-collections-galaxy.sh.sha256 > /dev/null 2>&1 && echo "✓ verify-collections-galaxy.sh integrity verified" || { echo "ERROR: verify-collections-galaxy.sh failed integrity check — possible tampering. Run: (cd scripts && sha256sum verify-collections-galaxy.sh > verify-collections-galaxy.sh.sha256)" >&2; exit 1; }
	cd collections-dist && sha256sum -c SHA256SUMS
	@# Verify collections against Galaxy API to detect supply chain tampering
	@scripts/verify-collections-galaxy.sh
	@echo ""
	@echo "Repository signing policy: .gpg-enforcement"
	@echo "  The bundled public key and checksum signature are placeholders."
	@echo "  GPG enforcement: $$(scripts/gpg-policy.sh); hashes and source checks remain active."
	@echo "  Set .gpg-enforcement to enabled after key/signature setup; see SECURITY.md."
	@echo ""
	$(INSTALL_COLLECTIONS)
	@# pre_flight_checks.yml requires vault.yml 0600; a umask-022 checkout leaves it 0644 until vault-init
	@vault=$$(bash scripts/vault-path.sh) || exit $$?; [ ! -f "$$vault" ] || chmod 600 "$$vault"
	$(MAKE) npm
	$(MAKE) hooks
	@# make all/check/minimal need .venv for rollout.py; only status/plan/apply/verify build it themselves.
	@# Last and non-fatal, so a PyPI outage or proxy still leaves the hooks installed.
	@$(MAKE) .venv || echo "WARN: .venv not built (needs PyPI and Python 3.12-3.14); make status retries it"
	@echo ""
	@echo "Bootstrap complete. Git hooks active."
	@echo ""
	@if [ -f config.yml ]; then \
		echo "Next: make setup-yubikeys (docs/first-provision.md step 3; skip only for a run without secrets), then make preflight (config.yml exists; keep it). Full first-run steps: docs/first-provision.md."; \
	else \
		echo "Next: cp default.config.yml config.yml, replace every CHANGE_ME (and set system_timezone), make setup-yubikeys, then make preflight. Full first-run steps: docs/first-provision.md."; \
	fi

# Fedora 41+ runs modular libvirt daemons (virtqemud.service Conflicts=libvirtd.service), so their
# sockets are enabled instead of the monolithic libvirtd. vagrant-libvirt uses qemu:///system;
# without the libvirt group every call needs a polkit admin prompt. gpasswd resolves SSSD/IdM
# users through NSS (usermod cannot). The box download is skipped when already added.
# molecule/vm uses its own 'laptop-setup' storage pool under /var/lib/libvirt/images: on CSB
# laptops IT points the 'default' pool at ~/VirtualMachines, which qemu cannot traverse into.
bootstrap-test: guard-not-root
	sudo dnf install -y libvirt vagrant vagrant-libvirt
	sudo systemctl enable --now virtqemud.socket virtnetworkd.socket virtstoraged.socket virtproxyd.socket
	@sudo virsh -c qemu:///system pool-info laptop-setup >/dev/null 2>&1 || \
		sudo virsh -c qemu:///system pool-define-as laptop-setup dir --target /var/lib/libvirt/images/laptop-setup
	@# pool-build only makes the folder: safe to repeat, so a run after one that failed here goes on from it
	@sudo virsh -c qemu:///system pool-info laptop-setup | grep -q '^State: *running' || { \
		sudo virsh -c qemu:///system pool-build laptop-setup && sudo virsh -c qemu:///system pool-start laptop-setup; }
	sudo virsh -c qemu:///system pool-autostart laptop-setup
	@# The monolithic libvirtd sockets conflict with the modular ones above (Conflicts=); keep them off.
	sudo systemctl disable --now libvirtd.socket libvirtd-ro.socket libvirtd-admin.socket
	@if getent group libvirt | cut -d: -f4 | tr , '\n' | grep -qx "$$USER"; then :; else \
		sudo gpasswd -a "$$USER" libvirt && echo "Added $$USER to the libvirt group: log out and back in before make test-vm"; fi
	@if vagrant box list 2>/dev/null | grep -q '^fedora/44-cloud .*libvirt'; then echo "Vagrant box fedora/44-cloud already present"; else \
		vagrant box add --name fedora/44-cloud --provider libvirt \
			--checksum-type sha256 --checksum 4695d5ef2bfcc882649b98de0c545d04671d2064f6609e7e68e606718c8333dc \
			https://dl.fedoraproject.org/pub/fedora/linux/releases/44/Cloud/x86_64/images/Fedora-Cloud-Base-Vagrant-libvirt-44-1.7.x86_64.vagrant.libvirt.box; fi

hooks:
	git config --local core.hooksPath .githooks
	@echo "Git hooks installed (core.hooksPath = .githooks)"

npm:
	@if command -v npm >/dev/null 2>&1; then \
		npm ci --ignore-scripts; \
	else \
		echo "NOTE: npm not found — commitlint stays off until nodejs and npm are installed (make packages), then run: make npm"; \
	fi

# Bootstrap's collection checks without its sudo package installs (e.g. after pulling a collections-dist bump). The install
# is clean because ansible-galaxy skips an installed version, so modified or dropped collections would otherwise linger.
collections: export PATH := $(CURDIR)/.venv/bin:$(PATH)
collections: guard-not-root .venv
	@[ ! -L collections ] || { echo "ERROR: collections is a symlink; refusing to delete through it" >&2; exit 1; }
	cd scripts && sha256sum -c verify-collections.sh.sha256 verify-collections-galaxy.sh.sha256
	cd collections-dist && sha256sum -c SHA256SUMS
	scripts/verify-collections-galaxy.sh
	rm -rf collections/ansible_collections
	$(INSTALL_COLLECTIONS)
	scripts/verify-collections.sh

vendor-collections: guard-not-root
	@mkdir -p collections-dist
	@# SECURITY: Download collection tarballs from Galaxy and cross-verify SHA256 against
	@# the Galaxy API metadata endpoint (artifact.sha256 field). NOTE: This is NOT independent
	@# verification — both CDN tarball and API metadata are galaxy.ansible.com infrastructure.
	@# If Galaxy is compromised, attacker controls both CDN and API, defeating this check.
	@# Mitigations: version pinning, mandatory code review, CI integrity checks, runtime verification.
	@# See SECURITY.md § "Ansible Collections Maintainer Identity Verification" for details.
	@# Run when bumping versions in requirements.yml, then update SHA256SUMS and git commit.
	env -u ANSIBLE_GALAXY_SERVER_LIST -u ANSIBLE_GALAXY_TOKEN ANSIBLE_GALAXY_SERVER=https://galaxy.ansible.com/ \
		ansible-galaxy collection download -r requirements.yml -p collections-dist/
	cd collections-dist && sha256sum *.tar.gz > SHA256SUMS
	scripts/verify-collections-galaxy.sh
	@echo "Regenerating Python manifest for supply chain verification..."
	python3 -I scripts/gen-collection-manifest.py collections-dist collections-dist/PYTHON_MANIFEST.json
	@echo ""
	@echo "Tarballs downloaded, API-verified, and manifest generated."
	@echo ""
	@echo "NEXT STEP (REQUIRED): Verify vendored tarballs against upstream GitHub sources:"
	@echo "  scripts/verify-vendor-tarball.sh"
	@echo ""
	@echo "Then review and commit: git diff collections-dist/"
	@echo "           git add collections-dist/ && git commit -s"

setup-yubikeys: guard-not-root
	scripts/setup-yubikeys.sh

ssh-keys: guard-not-root
	scripts/ssh-keys.sh

github-ssh-keys: guard-not-root
	scripts/github-ssh-keys.sh

# LastPass -> Bitwarden: EXPORT=<decrypted LastPass CSV on tmpfs/RAM disk>; DRY_RUN=1 counts only. Prints counts only and
# removes the export when it ends (docs/password-migration.md). Needs `bw` logged in and unlocked (BW_SESSION).
pw-migrate: guard-not-root
	@python3 -I scripts/pw-migrate.py

# Agent credential vault (docs/agent-vault.md). setup: store the read-only Secrets Manager token in the OS keyring (hidden
# prompt); add NAME=...: create one secret with hidden prompts; check: the token works. Nothing here prints a secret.
agent-cred-setup: guard-not-root
	@$(HOME)/.local/bin/agent-cred setup

agent-cred-add: guard-not-root
	@test -n "$$NAME" || { echo "usage: make agent-cred-add NAME=gym" >&2; exit 2; }
	@$(HOME)/.local/bin/agent-cred add "$$NAME"

agent-cred-check: guard-not-root
	@$(HOME)/.local/bin/agent-cred check

# With USBGuard running: allow blocked USB devices now and save their rules. Otherwise: only save
# rules for connected devices no rule covers yet. Rules go to config.yml for the next `make apply CHUNK=sys_usbguard`.
usb-add: guard-not-root
	python3 -I scripts/usb-add.py

# Accept the current filesystem as the AIDE baseline after expected changes (dnf upgrade,
# new tools). aide --update exits 1-7 when it found changes; 8+ is an error.
aide-rebaseline: guard-not-root
	@# Review the changes aide reports before accepting them: anything listed becomes trusted.
	sudo sh -c 'cd /var/lib/aide || exit 1; aide --update; rc=$$?; \
		if [ $$rc -ge 8 ]; then rm -f aide.db.new.gz; echo "aide --update failed (exit $$rc); baseline unchanged" >&2; exit 1; fi; \
		printf "Accept the changes above as the new baseline? [y/N] "; read -r a; \
		case "$$a" in y|Y) cp -p aide.db.gz aide.db.gz.prev && mv aide.db.new.gz aide.db.gz \
			&& rm -f rebaseline-pending rebaseline-pending.run \
			&& echo "Baseline updated (previous kept as /var/lib/aide/aide.db.gz.prev).";; \
		*) rm -f aide.db.new.gz; echo "Baseline unchanged." >&2; exit 1;; esac'

update: guard-not-root rollout-banner preflight
	$(MAKE) npm
	$(MAKE) collections
	$(RUN_AND_STAMP) ansible-playbook site.yml --ask-become-pass -e git_repos_pull=true

# --- Individual roles ---

# Targets without --ask-become-pass skip become-tagged tasks: the always-tagged system
# audits in the sudo play would otherwise call sudo with no password and fail.
dotfiles: guard-not-root rollout-banner
	$(RUN_AND_STAMP) ansible-playbook site.yml --tags common,dotfiles --skip-tags become

packages: guard-not-root rollout-banner
	$(RUN_AND_STAMP) ansible-playbook site.yml --tags common,packages --ask-become-pass

repos: guard-not-root rollout-banner
	$(RUN_AND_STAMP) ansible-playbook site.yml --tags common,git_repos --skip-tags become

notes: guard-not-root rollout-banner
	$(RUN_AND_STAMP) ansible-playbook site.yml --tags common,notes --skip-tags become

repos-%: guard-not-root rollout-banner
	$(RUN_AND_STAMP) ansible-playbook site.yml --tags common,git_repos -e repo_category=$* --skip-tags become

ssh: guard-not-root rollout-banner
	$(RUN_AND_STAMP) ansible-playbook site.yml --tags common,ssh --skip-tags become

desktop: guard-not-root rollout-banner
	$(RUN_AND_STAMP) ansible-playbook site.yml --tags common,desktop --ask-become-pass

system: guard-not-root rollout-banner
	$(RUN_AND_STAMP) ansible-playbook site.yml --tags common,system --ask-become-pass

repos-dnf:
	@echo 'ERROR: Did you mean: make repos_dnf (underscore) -- manages DNF package repositories' >&2 && exit 1

repos_dnf: guard-not-root rollout-banner
	$(RUN_AND_STAMP) ansible-playbook site.yml --tags common,repos_dnf --ask-become-pass

redhat: guard-not-root rollout-banner
	$(RUN_AND_STAMP) ansible-playbook site.yml --tags common,redhat --ask-become-pass

# Linux: sudo for the rootless-podman prerequisites and kind modules; macOS has no root steps here, so no prompt.
containers: guard-not-root rollout-banner
	$(RUN_AND_STAMP) ansible-playbook site.yml --tags common,containers $(if $(filter Darwin,$(shell uname -s)),--skip-tags become,--ask-become-pass)

# Linux: sudo for the sandbox packages and logrotate; macOS has no root steps here (agents is sudo_macos: false), so no prompt.
claude: guard-not-root rollout-banner
	$(RUN_AND_STAMP) ansible-playbook site.yml --tags common,claude $(if $(filter Darwin,$(shell uname -s)),--skip-tags become,--ask-become-pass)

# acli (Jira) login alone, from vault_acli_api_token: the claude role's acli tasks, no sudo. Like make claude, it does
# nothing while rollout_enable leaves out the agents chunk.
acli-login: guard-not-root rollout-banner
	$(VERIFY_AND_RUN) ansible-playbook site.yml --tags common,acli --skip-tags become

codex: guard-not-root rollout-banner
	$(RUN_AND_STAMP) ansible-playbook site.yml --tags common,codex --skip-tags become

# --- Audit and testing ---

workstation-audit: guard-not-root
	python3 -I scripts/workstation-audit.py --output "$(HOME)/workstation-audit-$$(date +%Y%m%d-%H%M%S).json"

migration-inventory: guard-not-root
	python3 -I scripts/migration-inventory.py --output "$(HOME)/migration-inventory-$$(date +%Y%m%d-%H%M%S).json"

# Per-profile bookmarks to import once into each Chrome profile (docs/chrome-bookmarks.md); never touches Chrome's files
chrome-bookmarks: guard-not-root .venv
	.venv/bin/python3 -I scripts/chrome-bookmarks.py

# Fill local_bookmarks.yml from the bookmarks already in each Chrome profile (reads Chrome's files, never writes them)
chrome-bookmarks-export: guard-not-root .venv
	.venv/bin/python3 -I scripts/chrome-bookmarks-export.py

# Complete encrypted bookmark backup in chrome-bookmarks/ (docs/chrome-bookmarks.md): encrypting needs only the public
# recipients; verify and install decrypt with a YubiKey touch
# MACHINE= names the archive (the script validates it; it reaches it through the environment, never the shell)
chrome-bookmarks-backup chrome-bookmarks-verify chrome-bookmarks-install: export CHROME_BOOKMARKS_MACHINE = $(MACHINE)
chrome-bookmarks-keys: export CHROME_BOOKMARKS_ADD_SERIAL = $(SERIAL)
chrome-bookmarks-backup: guard-not-root .venv
	.venv/bin/python3 -I scripts/chrome-bookmarks-backup.py $(if $(filter 1,$(FORCE)),--force) $(if $(filter 1,$(ALLOW_RUNNING)),--allow-running)

chrome-bookmarks-keys: guard-not-root .venv
	.venv/bin/python3 -I scripts/chrome-bookmarks-backup.py --keys

chrome-bookmarks-verify: guard-not-root .venv
	.venv/bin/python3 -I scripts/chrome-bookmarks-install.py --verify-only

chrome-bookmarks-install: guard-not-root .venv
	.venv/bin/python3 -I scripts/chrome-bookmarks-install.py $(if $(filter 1,$(REPLACE)),--replace)

# Curated shared/work/personal sets in chrome-bookmarks/curated.yml.age (docs/chrome-bookmarks.md): edit and verify
# decrypt with a YubiKey touch; check and seal (FILE=, a plaintext outside the repo or gitignored) need no key. Without
# MACHINE=, chrome-bookmarks-install installs these sets once curated.yml.age exists.
chrome-bookmarks-check chrome-bookmarks-seal: export CHROME_BOOKMARKS_FILE = $(FILE)
chrome-bookmarks-edit: guard-not-root .venv
	.venv/bin/python3 -I scripts/chrome-bookmarks-curated.py edit

chrome-bookmarks-check: guard-not-root .venv
	.venv/bin/python3 -I scripts/chrome-bookmarks-curated.py check

chrome-bookmarks-seal: guard-not-root .venv
	.venv/bin/python3 -I scripts/chrome-bookmarks-curated.py seal

chrome-bookmarks-curated-verify: guard-not-root .venv
	.venv/bin/python3 -I scripts/chrome-bookmarks-curated.py verify

# The declared extensions a personal profile lacks (desktop_chrome_extensions, docs/chrome.md), each opened in its
# profile to add by hand; the URLs are printed without a display. Uses the settings the last chrome chunk run rendered.
chrome-extensions: guard-not-root
	@test -f "$$HOME/.config/laptop-setup/chrome.json" || { echo "Chrome is not set up yet: run make apply CHUNK=chrome first"; exit 1; }
	python3 -I roles/desktop/files/chrome.py open "$$HOME/.config/laptop-setup/chrome.json"

# The agents' Chrome profile (docs/chrome.md § Claude in Chrome): installs Claude Code's native host, reports every
# profile, opens only the pages still needed and prints the clicks left. Re-run after the clicks; NOOPEN=1 prints.
chrome-agents-setup: guard-not-root
	python3 -I scripts/chrome-agents-setup.py $(if $(filter 1,$(NOOPEN)),--no-open)


preflight:
	scripts/preflight.sh

csb-audit: guard-not-root
	scripts/preflight.sh --no-key
	$(VERIFY_AND_RUN) ansible-playbook site.yml --tags common --check -v --skip-tags become

# Full dry run of every play, including the sudo system play; run before 'make all'.
# 'make check' and 'make all' log to ~/.cache/laptop-setup/logs/<target>-latest.log.
check: guard-not-root rollout-banner preflight
	$(VERIFY_AND_RUN) --run-log=check ansible-playbook site.yml --check --diff --ask-become-pass

# --- Chunks (registry: group_vars/all/rollout.yml; design: docs/rollout-plan.md) ---
# status: which chunks are on (config.yml rollout_enable). plan: preview one chunk (CHUNK=name). apply: apply exactly one enabled chunk. verify: run only the smoke checks mapped to it.
# Validate rollout_enable (config.yml) first and print which chunks are skipped, before preflight or any sudo prompt.
rollout-banner:
	@if [ -x .venv/bin/python3 ]; then .venv/bin/python3 -I scripts/rollout.py banner || exit 2; fi

state:
	@$(MACHINE_STATE) report $(if $(filter 1,$(QUICK)),--quick) $(if $(filter 1,$(JSON)),--json)

state-summary:
	@state_py=$(STATE_ANY_PYTHON) || { printf '%s\n' 'ERROR: state-summary needs Python 3' >&2; exit 2; }; \
	"$$state_py" -I scripts/machine-state.py summary

# HAS=<commit> CHUNK=<name> reach the script through the environment, never as shell text.
machines:
	@state_py=$(STATE_ANY_PYTHON) || { printf '%s\n' 'ERROR: machines needs Python 3' >&2; exit 2; }; \
	"$$state_py" -I -B scripts/machine-board.py show --has="$$HAS" --chunk="$$CHUNK"

status: .venv
	@.venv/bin/python3 -I scripts/rollout.py status

plan: guard-not-root .venv rollout-banner
	@[ -n "$$CHUNK" ] || { echo "usage: make plan CHUNK=<name>  (the whole enabled list: make check; names: make status)" >&2; exit 2; }
	@args=$$(.venv/bin/python3 -I scripts/rollout.py chunk-args --preview $(if $(filter 1,$(NOSUDO)),--no-sudo) $(if $(filter 1,$(NOKEY)),--no-key) "$$CHUNK") || exit 2; \
	  $(VERIFY_AND_RUN) ansible-playbook site.yml $$args --check --diff

# CHUNK reaches each recipe through the environment, never as shell text (no injection via its value).
apply: guard-not-root .venv
	@[ "$(origin CHUNK)" = "command line" ] && [ -n "$$CHUNK" ] || { echo "usage: make apply CHUNK=<name>  (names: make status)" >&2; exit 2; }
	@args=$$(.venv/bin/python3 -I scripts/rollout.py chunk-args $(if $(filter 1,$(NOSUDO)),--no-sudo) $(if $(filter 1,$(NOKEY)),--no-key) "$$CHUNK") || exit 2; \
	  $(GUARD_APPLY) --target apply "$$CHUNK" --wrapper-args $$args; [ $$? -ne 3 ] || exit 125; \
	  $(VERIFY_AND_RUN) ansible-playbook site.yml $$args; rc=$$?; \
	  stamped=0; if [ $$rc -ne 125 ] && { $(STAMP_STATE) stamp --target apply --exit-code $$rc "$$CHUNK" --wrapper-args $$args; }; then stamped=1; fi; \
	  if [ $$rc -eq 0 ]; then .venv/bin/python3 -I scripts/rollout.py next-step "$$CHUNK"; fi; \
	  if [ $$stamped -eq 1 ]; then $(BOARD_PUBLISH); $(OWNER_LEFT); fi; exit $$rc

verify: .venv
	@.venv/bin/python3 -I scripts/rollout.py verify "$$CHUNK"

# NOTE: includes test-macos — requires macOS runner. On Linux use: make test
ci: lint syntax-check test-scripts test-poller test-gitleaks test-fedora test-rocky test-debian test-macos test-container test-container-offline test-container-offline-distrobox test-packages-binaries test-distrobox-role test-ssti-guard

lint: export PATH := $(CURDIR)/.venv/bin:$(PATH)
lint: .venv shellcheck markdownlint check-vars-sync
	@cd scripts && sha256sum -c verify-collections.sh.sha256 > /dev/null 2>&1 && echo "✓ verify-collections.sh integrity verified" || { echo "ERROR: verify-collections.sh failed integrity check — possible tampering"; exit 1; }
	@cd scripts && sha256sum -c verify-ansible-args.sh.sha256 > /dev/null 2>&1 && echo "✓ verify-ansible-args.sh integrity verified" || { echo "ERROR: verify-ansible-args.sh failed integrity check — possible tampering"; exit 1; }
	$(VERIFY_AND_RUN) .venv/bin/ansible-lint
	$(VERIFY_AND_RUN) .venv/bin/yamllint --strict .
	@if command -v actionlint >/dev/null 2>&1; then actionlint -color; else echo "SKIP: actionlint not installed (run: make packages)"; fi
	@if command -v zizmor >/dev/null 2>&1; then zizmor .github/; else echo "SKIP: zizmor not installed (run: make packages)"; fi

check-vars-sync: .venv
	$(VERIFY_AND_RUN) .venv/bin/python3 -I scripts/check-vars-sync.py

# A .venv built on a Python newer than 3.14 (or whose interpreter no longer runs) is rebuilt by the recipe below, but make
# runs that recipe only when the lock is newer than .venv: a venv made by Homebrew's python3 (3.15) after the last lock change
# would stay, and ansible-core fails on it (AttributeError: module 'dataclasses' has no attribute '_is_type'). Phony then.
override VENV_TOO_NEW := $(shell { [ -x .venv/bin/python ] || [ -L .venv/bin/python ]; } && \
	! .venv/bin/python -I -S -c 'import sys; sys.exit(sys.version_info[:2] > (3, 14))' >/dev/null 2>&1 && echo yes)
ifeq ($(VENV_TOO_NEW),yes)
.PHONY: .venv
endif

.venv: requirements-test.lock
	@# Prefer python3.14: Homebrew python3 is 3.15, the lock has no cp315 wheels, ansible-core supports up to 3.14.
	@# A venv already built on a newer Python is rebuilt; ensurepip is checked because Debian splits it out.
	@if { [ -x .venv/bin/python ] || [ -L .venv/bin/python ]; } && \
		! .venv/bin/python -I -S -c 'import sys; sys.exit(sys.version_info[:2] > (3, 14))' >/dev/null 2>&1; then \
		echo "Rebuilding .venv: its Python is newer than 3.14 or no longer runs"; rm -rf .venv; fi
	@test -x .venv/bin/python || { py=python3; python3.14 -I -c 'import ensurepip' >/dev/null 2>&1 && py=python3.14; \
		$$py -I -S -c 'import sys; sys.exit(sys.version_info[:2] > (3, 14))' || { \
		echo "ERROR: .venv needs Python 3.14 or older (ansible-core and the lock stop at 3.14), but $$py is newer or" \
			"does not run, and no python3.14 with ensurepip was found. Install it (macOS: brew install python@3.14;" \
			"Debian: apt install python3.14-venv), then run make again." >&2; exit 1; }; \
		$$py -m venv .venv || { rm -rf .venv; exit 1; }; }
	@touch -t 197001010000 .venv  # stale until the final touch: a failed pip step is retried next run
	.venv/bin/pip install --require-hashes -r requirements-test.lock
	touch .venv

# Regenerate the hash-pinned lockfile (run after editing requirements-test.txt)
pip-lock: .venv
	.venv/bin/pip-compile --generate-hashes --allow-unsafe --output-file=requirements-test.lock requirements-test.txt

# Sync .venv to match the lockfile exactly (removes packages not pinned in requirements-test.lock)
pip-sync: .venv
	.venv/bin/pip-sync requirements-test.lock

syntax-check: .venv
	$(VERIFY_AND_RUN) .venv/bin/ansible-playbook site.yml --syntax-check

shellcheck:
	shellcheck -S warning roles/dotfiles/files/gh-keyring-guard roles/dotfiles/files/acli-session-guard roles/dotfiles/files/keyring-ctl roles/dotfiles/files/*.sh scripts/*.sh roles/claude/files/*.sh roles/common/files/*.sh roles/packages/files/*.sh roles/repos_dnf/files/*.sh .githooks/pre-commit .githooks/commit-msg .githooks/prepare-commit-msg .githooks/pre-push roles/dotfiles/files/git-template-* roles/dotfiles/files/vpn-stranded roles/claude/files/claude-marketplace-refresh

markdownlint:
	@if [ -d node_modules ]; then npm run lint:markdown; \
	else echo "SKIP: node_modules absent — run: npm ci --ignore-scripts"; fi

commitlint:
	@if [ -d node_modules ]; then npx --no -- commitlint --from origin/main --to HEAD; \
	else echo "SKIP: node_modules absent — run: npm ci --ignore-scripts"; fi

# Container-based molecule tests + script tests (Podman, no libvirt required).
# Matches CI molecule coverage (test-macos excluded — requires macOS runner).
# For VM tests: make test-vm (requires: make bootstrap-test first).
test: shellcheck test-scripts test-poller test-fedora test-rocky test-debian test-container test-container-offline test-container-offline-distrobox test-packages-binaries test-distrobox-role test-ssti-guard

# Run the hook tests and scripts/test-*.py suites.
TEST_SCRIPTS := \
	'.venv/bin/python3 -I scripts/test-accept-fleet-sign.py' \
	'.venv/bin/python3 -I scripts/test-accept-post-sign.py' \
	'.venv/bin/python3 -I scripts/test-owner-todo.py' \
	'.venv/bin/python3 -I scripts/test-makefile-dispatch.py' \
	'.venv/bin/python3 -I scripts/test-agent-host-fda.py' \
	'.venv/bin/python3 -I scripts/test-agent-unsigned.py' \
	'.venv/bin/python3 -I scripts/test-widgets.py' \
	'.venv/bin/python3 -I scripts/test-launchd-launcher.py' \
	'.venv/bin/python3 -I scripts/test-logins.py' \
	'.venv/bin/python3 -I scripts/test-gh-keyring-guard.py' \
	'.venv/bin/python3 -I scripts/test-acli-session-guard.py' \
	'.venv/bin/python3 -I scripts/test-keyring-ctl.py' \
	'bash scripts/test-hooks-security.sh' \
	'.venv/bin/python3 -I scripts/test-config-parser.py' \
	'.venv/bin/python3 -I scripts/test-checkout-guard.py' \
	'.venv/bin/python3 -I scripts/test-pre-push.py' \
	'.venv/bin/python3 -I scripts/test-vault-stub.py' \
	'.venv/bin/python3 -I scripts/test-workflow-guards.py' \
	'.venv/bin/python3 -I scripts/test-pinned-git.py' \
	'.venv/bin/python3 -I scripts/test-auto-updates.py' \
	'.venv/bin/python3 -I scripts/test-auto-apply.py' \
	'.venv/bin/python3 -I scripts/test-net-menu.py' \
	'.venv/bin/python3 -I scripts/test-pw-migrate.py' \
	'.venv/bin/python3 -I scripts/test-hook-baselines.py' \
	'.venv/bin/python3 -I scripts/test-commit-message.py' \
	'.venv/bin/python3 -I scripts/test-codex-trailer-strip.py' \
	'.venv/bin/python3 -I scripts/test-bootstrap-hooks.py' \
	'.venv/bin/python3 -I scripts/test-aerospace-terminal.py' \
	'.venv/bin/python3 -I scripts/test-aerospace-ffm-guard.py' \
	'.venv/bin/python3 -I scripts/test-macos-wallpaper.py' \
	'.venv/bin/python3 -I scripts/test-audit-policy.py' \
	'.venv/bin/python3 -I scripts/test-brew-update.py' \
	'.venv/bin/python3 -I scripts/test-chrony-template.py' \
	'.venv/bin/python3 -I scripts/test-kernel-cmdline.py' \
	'.venv/bin/python3 -I scripts/test-podman-distrobox.py' \
	'.venv/bin/python3 -I scripts/test-ssh-known-hosts.py' \
	'.venv/bin/python3 -I scripts/test-sshd-template.py' \
	'.venv/bin/python3 -I scripts/test-sysctl-template.py' \
	'.venv/bin/python3 -I scripts/test-rendered-configs.py' \
	'.venv/bin/python3 -I scripts/test-module-args.py' \
	'.venv/bin/python3 -I scripts/test-pam-faillock-debian.py' \
	'.venv/bin/python3 -I scripts/test-critical-assertions.py' \
	'.venv/bin/python3 -I scripts/test-csb-report.py' \
	'.venv/bin/python3 -I scripts/test-dnf-package-list.py' \
	'.venv/bin/python3 -I scripts/test-claude-settings-merge.py' \
	'.venv/bin/python3 -I scripts/test-agent-config-sync.py' \
	'.venv/bin/python3 -I scripts/test-agent-handoff.py' \
	'.venv/bin/python3 -I scripts/test-agent-deferred.py' \
	'.venv/bin/python3 -I scripts/test-agent-notes.py' \
	'.venv/bin/python3 -I scripts/test-agent-review.py' \
	'.venv/bin/python3 -I scripts/test-agentd-recover.py' \
	'.venv/bin/python3 -I scripts/test-agentd-restart.py' \
	'.venv/bin/python3 -I scripts/test-todo-here.py' \
	'.venv/bin/python3 -I scripts/test-agent-cred.py' \
	'.venv/bin/python3 -I scripts/test-slot-watch.py' \
	'.venv/bin/python3 -I scripts/test-slot-inspect.py' \
	'.venv/bin/python3 -I scripts/test-agent-shop-ready.py' \
	'.venv/bin/python3 -I scripts/test-agent-layout.py' \
	'.venv/bin/python3 -I scripts/test-claude-file-heredoc-guard.py' \
	'.venv/bin/python3 -I scripts/test-claude-ask-guard.py' \
	'.venv/bin/python3 -I scripts/test-claude-background-guard.py' \
	'.venv/bin/python3 -I scripts/test-agent-wait.py' \
	'.venv/bin/python3 -I scripts/test-agent-guide.py' \
	'.venv/bin/python3 -I scripts/test-claude-project-modes.py' \
	'.venv/bin/python3 -I scripts/test-agent-trust.py' \
	'.venv/bin/python3 -I scripts/test-data-group.py' \
	'.venv/bin/python3 -I scripts/test-browser-cli.py' \
	'.venv/bin/python3 -I scripts/test-agents-chrome-profile.py' \
	'.venv/bin/python3 -I scripts/test-chrome-agents-setup.py' \
	'.venv/bin/python3 -I scripts/test-git-repos.py' \
	'.venv/bin/python3 -I scripts/test-agent-getty.py' \
	'.venv/bin/python3 -I scripts/test-agent-start.py' \
	'.venv/bin/python3 -I scripts/test-agentd.py' \
	'.venv/bin/python3 -I scripts/test-agent-issue.py' \
	'.venv/bin/python3 -I scripts/test-agentd-startstop.py' \
	'.venv/bin/python3 -I scripts/test-agent-swarm.py' \
	'.venv/bin/python3 -I scripts/test-fleet-sign.py' \
	'.venv/bin/python3 -I scripts/test-fleet-hashes-check.py' \
	'.venv/bin/python3 -I scripts/test-fleet-agents.py' \
	'.venv/bin/python3 -I scripts/test-agents-report.py' \
	'.venv/bin/python3 -I scripts/test-agents-swarm-paths.py' \
	'.venv/bin/python3 -I scripts/test-rehearse-fleet.py' \
	'.venv/bin/python3 -I scripts/test-yubikey-check.py' \
	'.venv/bin/python3 -I scripts/test-schedule-review.py' \
	'.venv/bin/python3 -I scripts/test-agent-artifacts.py' \
	'.venv/bin/python3 -I scripts/test-yubikey-sync.py' \
	'.venv/bin/python3 -I scripts/test-delegate-cron.py' \
	'.venv/bin/python3 -I scripts/test-delegate-cron-scenarios.py' \
	'.venv/bin/python3 -I scripts/test-delegate-cron-prefetch.py' \
	'.venv/bin/python3 -I scripts/test-chrome-bookmarks.py' \
	'.venv/bin/python3 -I scripts/test-chrome-bookmarks-export.py' \
	'.venv/bin/python3 -I scripts/test-chrome-bookmarks-install.py' \
	'.venv/bin/python3 -I scripts/test-chrome-bookmarks-curated.py' \
	'.venv/bin/python3 -I scripts/test-smoke-test.py' \
	'.venv/bin/python3 -I scripts/test-workstation-audit.py' \
	'.venv/bin/python3 -I scripts/test-go-checksum.py' \
	'.venv/bin/python3 -I scripts/test-drive-sync.py' \
	'.venv/bin/python3 -I scripts/test-chrome.py' \
	'.venv/bin/python3 -I scripts/test-pull.py' \
	'.venv/bin/python3 -I scripts/test-pr-land.py' \
	'.venv/bin/python3 -I scripts/test-push-checked.py' \
	'.venv/bin/python3 -I scripts/test-worktree-prep.py' \
	'.venv/bin/python3 -I scripts/test-vault-path.py' \
	'.venv/bin/python3 -I scripts/test-vault-lock.py' \
	'.venv/bin/python3 -I scripts/test-machine-lock.py' \
	'.venv/bin/python3 -I scripts/test-venv-python.py' \
	'.venv/bin/python3 -I scripts/test-laptop-migration.py' \
	'.venv/bin/python3 -I scripts/test-claude-privacy.py' \
	'.venv/bin/python3 -I scripts/test-agent-tmp.py' \
	'.venv/bin/python3 -I scripts/test-agent-orphan-reap.py' \
	'.venv/bin/python3 -I scripts/test-chrome-clone-clean.py' \
	'.venv/bin/python3 -I scripts/test-delegate-budget-log.py' \
	'.venv/bin/python3 -I scripts/test-claude-marketplace-refresh.py' \
	'.venv/bin/python3 -I scripts/test-claude-unit-allowlist.py' \
	'.venv/bin/python3 -I scripts/test-delegate-lapse-burner.py' \
	'.venv/bin/python3 -I scripts/test-delegate-cron-watch.py' \
	'.venv/bin/python3 -I scripts/test-stage-delegate-cron.py' \
	'.venv/bin/python3 -I scripts/test-ansible-input-guards.py' \
	'.venv/bin/python3 -I scripts/test-usb-add.py' \
	'.venv/bin/python3 -I scripts/test-vault-import.py' \
	'.venv/bin/python3 -I scripts/test-vault-shared.py' \
	'.venv/bin/python3 -I scripts/test-yubikey-lib.py' \
	'.venv/bin/python3 -I scripts/test-vault-signing-key.py' \
	'.venv/bin/python3 -I scripts/test-vault-ssh-auth-keys.py' \
	'.venv/bin/python3 -I scripts/test-vault-acli-token.py' \
	'.venv/bin/python3 -I scripts/test-agent-notes-init.py' \
	'.venv/bin/python3 -I scripts/test-vault-gh-review-token.py' \
	'.venv/bin/python3 -I scripts/test-swarm-gh.py' \
	'.venv/bin/python3 -I scripts/test-vault-merge.py' \
	'.venv/bin/python3 -I scripts/test-repos-dnf.py' \
	'.venv/bin/python3 -I scripts/test-setuid-scan.py' \
	'.venv/bin/python3 -I scripts/test-setup-yubikeys.py' \
	'.venv/bin/python3 -I scripts/test-ssh-keys.py' \
	'.venv/bin/python3 -I scripts/test-verify-collections-galaxy.py' \
	'.venv/bin/python3 -I scripts/test-collection-source-verifier.py' \
	'.venv/bin/python3 -I scripts/test-machine-state.py' \
	'.venv/bin/python3 -I scripts/test-machine-board.py' \
	'.venv/bin/python3 -I scripts/test-keyless.py' \
	'.venv/bin/python3 -I scripts/test-rollout.py' \
	'bash test-var-override.sh'

# Suites run in parallel (one per CPU; JOBS=1 for serial order); each failure prints its full output. The
# TEST_SPLIT suites, the slowest, run one process per test method (per class for a class with setUpClass).
# SHARD=K/N runs slice K of N (CI runs the slices as parallel jobs); TEST_LIST=1 prints the commands instead. Both count
# only on the make command line: a stray environment variable must not shrink make gate to a slice or a listing.
TEST_SPLIT := test-laptop-migration.py test-workstation-audit.py test-ansible-input-guards.py test-config-parser.py \
	test-rendered-configs.py test-aerospace-terminal.py test-browser-cli.py test-vault-shared.py test-keyless.py \
	test-vault-merge.py test-agent-getty.py test-agent-start.py test-smoke-test.py test-repos-dnf.py test-agent-tmp.py \
	test-rollout.py test-agent-config-sync.py test-logins.py test-agentd.py test-drive-sync.py

# Gates, test suites and molecule runs go one at a time per user, and only when memory allows (scripts/machine-lock.py):
# a memory check alone would pass jobs that start together before either has grown. GATE_LOCK=0 skips the queue, whose
# wait has no limit (only the memory wait does).
HEAVY = .venv/bin/python3 -I scripts/machine-lock.py $(if $(filter 0,$(GATE_LOCK)),--shared) gate --
test-scripts: .venv
	$(if $(filter command line,$(origin TEST_LIST)),,$(HEAVY)) \
		.venv/bin/python3 -I scripts/run-tests.py $(addprefix --split ,$(TEST_SPLIT)) \
		$(if $(filter command line,$(origin SHARD)),--shard $(SHARD)) \
		$(if $(filter command line,$(origin TEST_LIST)),--list) -- $(TEST_SCRIPTS)

# Local pre-commit gate: lint, syntax-check, check-vars-sync and test-scripts side by side, at the lowest CPU priority
# so a VM or a desktop on the same machine keeps running smoothly (an idle machine runs it just as fast). Gates from
# several worktrees queue behind one per-user lock (scripts/machine-lock.py): one gate with every core beats three
# thrashing. GATE_LOCK=0 skips the lock, not the memory check.
gate: .venv
	$(HEAVY) \
		nice -n 19 $(MAKE) --no-print-directory -j4 --output-sync=target lint syntax-check test-scripts

# --output-sync needs GNU make 4: say so while the Makefile is read, before anything runs (with -j or -k too), not
# "unrecognized option" after the venv is built. macOS ships make 3.81; the dotfiles chunk puts Homebrew's first on PATH.
ifneq ($(filter gate,$(MAKECMDGOALS)),)
ifneq ($(filter 0.% 1.% 2.% 3.%,$(MAKE_VERSION)),)
$(error make gate needs GNU make 4 or later, this is $(MAKE_VERSION). macOS: brew install make and run gmake gate, or make apply CHUNK=dotfiles NOSUDO=1 to put it first on PATH)
endif
endif

# Regression checks for the pinned secret scanner configuration.
test-gitleaks:
	python3 -I scripts/test-gitleaks-config.py

# Unit tests for roles/claude/files/claude-queue-poller.sh internal helpers.
test-poller:
	scripts/test-queue-poller.sh

# The VM scenario talks to qemu:///system: fail early with the fix instead of a polkit error.
test-vm: export PATH := $(CURDIR)/.venv/bin:$(PATH)
test-vm: guard-libvirt-group .venv
	$(HEAVY) $(VERIFY_AND_RUN) .venv/bin/molecule test -s vm
guard-libvirt-group:
	@id -nG | tr ' ' '\n' | grep -qx libvirt || { echo "ERROR: $$USER is not in the libvirt group in this session. Run make bootstrap-test, then log out and back in." >&2; exit 1; }

test-%: export PATH := $(CURDIR)/.venv/bin:$(PATH)
test-%: .venv
	$(HEAVY) $(VERIFY_AND_RUN) .venv/bin/molecule test -s $*

smoke-test:
	scripts/smoke-test.sh

smoke-test-container: export CONTAINER ?= @config
smoke-test-container:
	@[[ $$CONTAINER =~ ^(@config|[a-zA-Z0-9_.-]+)$$ ]] || { echo 'ERROR: invalid CONTAINER name' >&2; exit 1; }
	scripts/smoke-test.sh --container "$$CONTAINER"

smoke-test-user:
	scripts/smoke-test.sh --user-only

logins: guard-not-root
	"$$HOME/.local/bin/logins"

relogin: guard-not-root
	"$$HOME/.local/bin/relogin"

# Only what an agent cannot do: pending chunks that need root or a key touch, logins that need a browser or SSO.
owner-todo: guard-not-root
	@owner_py=$(STATE_PYTHON) || { printf '%s\n' 'ERROR: owner-todo needs Python 3 with PyYAML (.venv, caller or system python3)' >&2; exit 2; }; \
	"$$owner_py" -I scripts/owner-todo.py $(if $(filter 1,$(JSON)),--json) $(if $(filter 1,$(FAST)),--fast) $(if $(filter 1,$(COUNT)),--count) $(if $(filter 1,$(WATCH)),--watch)

owner-ack: guard-not-root
	@[ -n "$$ID" ] || { printf '%s\n' 'ERROR: usage: make owner-ack ID=<step>  (the id is the name make owner-todo shows)' >&2; exit 2; }
	@owner_py=$(STATE_PYTHON) || { printf '%s\n' 'ERROR: owner-ack needs Python 3 with PyYAML (.venv, caller or system python3)' >&2; exit 2; }; \
	"$$owner_py" -I scripts/owner-todo.py --ack "$$ID"

# --- Vault ---

vault-init: guard-not-root
	scripts/vault-init.sh

# A new machine reusing another's encrypted vault (docs/migration-checklist.md); FROM reaches the script through the
# environment, never as shell text.
vault-import: guard-not-root
	@[ "$(origin FROM)" = "command line" ] && [ -n "$$FROM" ] || { echo "usage: make vault-import FROM=PATH|HOST:PATH  (an encrypted vault.yml, or a directory with one)" >&2; exit 2; }
	@scripts/vault-import.sh "$$FROM"

# Once the shared vault is active here (docs/shared-vault.md), edit and view go through it: pull first, and an edit is
# committed and pushed to the laptop-secrets repository for every machine.
vault-edit:
	@python3 -I scripts/vault-lock.py -- sh -c 'vault=$$(bash scripts/vault-path.sh) || exit $$?; \
	scripts/vault-shared.sh active; rc=$$?; case $$rc in 0) exec scripts/vault-shared.sh edit;; 3) ;; *) exit $$rc;; esac; \
	EDITOR= VISUAL= ANSIBLE_EDITOR= exec $(VERIFY_AND_RUN) ansible-vault edit "$$vault"'

# Fast-forward this checkout, keeping a local vault marked skip-worktree (plain git pull refuses when the stub changes)
pull:
	@scripts/pull.sh && scripts/vault-shared.sh refresh-helper

# Ready a second worktree for make gate (dummy vault-pass.sh, npm, collections); refuses in the main checkout.
worktree-prep:
	@scripts/worktree-prep.sh

vault-view:
	@python3 -I scripts/vault-lock.py -- sh -c 'vault=$$(bash scripts/vault-path.sh) || exit $$?; \
	scripts/vault-shared.sh active; rc=$$?; case $$rc in 0) exec scripts/vault-shared.sh view;; 3) ;; *) exit $$rc;; esac; \
	PAGER= ANSIBLE_PAGER= MANPAGER= SYSTEMD_PAGER= EDITOR= VISUAL= ANSIBLE_EDITOR= exec $(VERIFY_AND_RUN) ansible-vault view "$$vault"'

# Shared vault (docs/shared-vault.md). NOPIN, RECIPIENT and FORCE reach the script through the environment only when
# given on the command line.
vault-share-init: guard-not-root
	@scripts/vault-shared.sh init

vault-join: guard-not-root
	@scripts/vault-shared.sh join

vault-add-key: guard-not-root
	@$(if $(filter command line,$(origin RECIPIENT)),,RECIPIENT= )$(if $(filter command line,$(origin FORCE)),,FORCE= )\
	scripts/vault-shared.sh add-key $(if $(filter command line,$(origin NOPIN)),$(if $(filter 1,$(NOPIN)),--no-pin))

vault-remove-key: guard-not-root
	@[ "$(origin RECIPIENT)" = "command line" ] || { echo "usage: make vault-remove-key RECIPIENT=age1..." >&2; exit 2; }
	@$(if $(filter command line,$(origin FORCE)),,FORCE= )scripts/vault-shared.sh remove-key "$$RECIPIENT"

vault-pull: guard-not-root
	@scripts/vault-shared.sh pull

# Copy an SSH signing key's files into the vault (no pasting): KEY defaults to ~/.ssh/id_ed25519_sk_signing; reads
# KEY and KEY.pub, prints nothing secret. With the shared vault active it is committed and pushed like vault-edit.
vault-signing-key: guard-not-root
	@$(if $(filter command line,$(origin KEY)),,KEY="$$HOME/.ssh/id_ed25519_sk_signing" )\
	python3 -I scripts/vault-lock.py -- sh -c 'vault=$$(bash scripts/vault-path.sh) || exit $$?; if scripts/vault-shared.sh active; then exec scripts/vault-shared.sh signing-key "$$KEY"; else rc=$$?; [ $$rc -eq 3 ] || exit $$rc; fi; \
	py=$$(command -v python3); "$$py" -I -c "import ansible" 2>/dev/null || py=.venv/bin/python3; \
	"$$py" -I scripts/vault-set-signing-key.py "$$KEY" "$$vault"; rc=$$?; [ $$rc -eq 3 ] && rc=0; exit $$rc'

# Append this machine's YubiKey SSH public keys (~/.ssh/id_ed25519_sk*.pub from make ssh-keys) that the vault's
# vault_ssh_auth_key_pub lacks, so every machine's authorized_keys takes them; public keys only, nothing removed. With
# the shared vault active it is committed and pushed like vault-edit.
vault-ssh-auth-keys: guard-not-root
	@python3 -I scripts/vault-lock.py -- sh -c 'vault=$$(bash scripts/vault-path.sh) || exit $$?; if scripts/vault-shared.sh active; then exec scripts/vault-shared.sh ssh-auth-keys "$$HOME/.ssh"; else rc=$$?; [ $$rc -eq 3 ] || exit $$rc; fi; \
	py=$$(command -v python3); "$$py" -I -c "import ansible" 2>/dev/null || py=.venv/bin/python3; \
	"$$py" -I scripts/vault-set-ssh-auth-keys.py "$$HOME/.ssh" "$$vault"; rc=$$?; [ $$rc -eq 3 ] && rc=0; exit $$rc'

# Copy the Drive token `drive-sync auth ACCOUNT` stored in ~/.config/rclone/drive-sync.conf (CONF=...) into the vault as
# vault_drive_tokens.ACCOUNT, printing nothing secret; make apply CHUNK=drive_sync then seeds it on machines that have
# no token (docs/drive-sync.md). With the shared vault active it is committed and pushed like vault-edit.
# WITH_CLIENT=1 (make drive-connect) also saves the remote's OAuth client, in the same edit.
vault-drive-token: guard-not-root
	@[ "$(origin ACCOUNT)" = "command line" ] && [ -n "$$ACCOUNT" ] || { echo "usage: make vault-drive-token ACCOUNT=<account> [CONF=~/.config/rclone/drive-sync.conf] [WITH_CLIENT=1]" >&2; exit 2; }
	@$(if $(filter command line,$(origin CONF)),,CONF="$$HOME/.config/rclone/drive-sync.conf" )$(if $(filter 1,$(WITH_CLIENT)),WC=--with-client,WC=) \
	python3 -I scripts/vault-lock.py -- sh -c 'vault=$$(bash scripts/vault-path.sh) || exit $$?; if scripts/vault-shared.sh active; then exec scripts/vault-shared.sh drive-token "$$ACCOUNT" "$$CONF" $$WC; else rc=$$?; [ $$rc -eq 3 ] || exit $$rc; fi; \
	py=$$(command -v python3); "$$py" -I -c "import ansible" 2>/dev/null || py=.venv/bin/python3; \
	"$$py" -I scripts/vault-set-drive-token.py $$WC "$$ACCOUNT" "$$CONF" "$$vault"; rc=$$?; [ $$rc -eq 3 ] && rc=0; exit $$rc'

# Connect this machine's Drive sync in one go (scripts/drive-connect.py, docs/drive-sync.md "One command"): the OAuth
# client from the downloaded JSON, the browser consent, one vault save of client and token, a keyless apply, a push.
drive-connect: guard-not-root .venv
	@.venv/bin/python3 -I scripts/drive-connect.py $(if $(filter command line,$(origin ACCOUNT)),--account "$$ACCOUNT") $(if $(filter command line,$(origin CLIENT_JSON)),--client-json "$$CLIENT_JSON")

# Merge a mode-0600 plaintext fragment, or a FILE.age sealed to your YubiKeys (opened into a 0600 file on tmpfs that is
# removed afterwards), without displaying private values. With the shared vault active it is committed and pushed like
# vault-edit (--dry-run publishes nothing).
VAULT_MERGE_FLAGS = $(if $(filter 1,$(FORCE)),--force) $(if $(filter 1,$(DRY_RUN)),--dry-run) $(if $(filter 1,$(ADD_AUTH_KEYS)),--add-auth-keys)
vault-merge: guard-not-root
	@[ "$(origin FILE)" = "command line" ] && [ -n "$$FILE" ] || { echo "usage: make vault-merge FILE=<path or path.age> [FORCE=1] [DRY_RUN=1] [ADD_AUTH_KEYS=1]" >&2; exit 2; }
	@python3 -I scripts/vault-lock.py -- sh -c 'vault=$$(bash scripts/vault-path.sh) || exit $$?; if scripts/vault-shared.sh active; then exec env -u FORCE scripts/vault-shared.sh merge "$$FILE" $(VAULT_MERGE_FLAGS); else rc=$$?; [ $$rc -eq 3 ] || exit $$rc; fi; \
	py=$$(command -v python3); "$$py" -I -c "import ansible" 2>/dev/null || py=.venv/bin/python3; \
	scripts/vault-shared.sh with-fragment "$$FILE" "$$py" -I scripts/vault-merge.py @FRAGMENT@ "$$vault" $(VAULT_MERGE_FLAGS); \
	rc=$$?; [ $$rc -eq 3 ] && rc=0; exit $$rc'

# Store an Atlassian API token in the vault (asked for with echo off, never printed), then log acli in with it. With the
# shared vault active it is committed and pushed like vault-edit. Exit 3 from the helper: the vault already held it.
acli-token: guard-not-root
	@python3 -I scripts/vault-lock.py -- sh -c 'vault=$$(bash scripts/vault-path.sh) || exit $$?; if scripts/vault-shared.sh active; then scripts/vault-shared.sh acli-token || exit $$?; else rc=$$?; [ $$rc -eq 3 ] || exit $$rc; \
	py=$$(command -v python3); "$$py" -I -c "import ansible" 2>/dev/null || py=.venv/bin/python3; \
	"$$py" -I scripts/vault-set-acli-token.py "$$vault"; rc=$$?; [ $$rc -eq 3 ] || [ $$rc -eq 0 ] || exit $$rc; fi'
	@$(MAKE) --no-print-directory acli-login

# This machine's agent-notes setup (docs/agent-notes-setup.md), the same command on every machine: a YubiKey touch opens the
# shared vault (a second signs its commit when the store entry is new), then the GitHub repository, this machine's keys and
# checkout, a sync and a check. REPO=owner/name names the repository when the entry is first made.
# The owner's: shows the macOS calendar permission prompt for the desktop Calendar card (desktop_widgets_calendar). It
# needs a terminal, so that no agent or script raises the prompt. The card shows at its next minute.
calendar-access: guard-not-root
	@[ "$$(uname)" = Darwin ] || { printf '%s\n' 'ERROR: calendar-access is for macOS' >&2; exit 2; }
	@[ -t 0 ] || { printf '%s\n' 'ERROR: calendar-access shows a permission prompt: run it yourself in a terminal' >&2; exit 2; }
	@app="$$HOME/.local/share/laptop-setup/widgets/DesktopCalendar.app"; cache="$$HOME/.cache/laptop-setup/widgets/cache"; \
	[ -x "$$app/Contents/MacOS/desktop-calendar" ] || { printf '%s\n' 'ERROR: not built: set desktop_widgets_calendar: true in config.yml, then make apply CHUNK=desktop NOSUDO=1' >&2; exit 2; }; \
	answer="$$cache/calendar-access.json"; mkdir -p "$$cache" && rm -f "$$answer" || exit 1; \
	/usr/bin/open -n -W "$$app" --args request "$$answer" || exit 1; \
	if grep -q '"access":"full"' "$$answer" 2>/dev/null; then \
	  rm -f "$$answer" "$$cache/calendar.json"; echo 'Calendar access given.'; \
	else \
	  rm -f "$$answer"; \
	  echo 'No calendar access: allow Desktop Calendar in System Settings > Privacy & Security > Calendars.' >&2; exit 1; \
	fi

agent-notes-init: guard-not-root
	@python3 -I scripts/agent-notes-init.py precheck
	@scripts/vault-shared.sh agent-notes $(if $(filter command line,$(origin REPO)),"$$REPO")

yubikey-check: guard-not-root
	@py=python3; [ -x .venv/bin/python3 ] && py=.venv/bin/python3; \
	set -f; for s in $$SERIALS; do case "$$s" in *[!0-9]*) echo "yubikey-check: SERIALS takes digits only (SERIALS=\"A B\")" >&2; exit 3;; esac; done; \
	"$$py" -I scripts/yubikey-check.py $$SERIALS; rc=$$?; \
	echo "yubikey-check: exit $$rc (0 equivalent, 1 differ, 2 unchecked, 3 usage)"; exit $$rc

# The guided fix for yubikey-check (docs/yubikeys.md): the plan only, or with APPLY=1 a walk through it in a terminal (each
# step runs one existing make target with the terminal attached). Like yubikey-check, any non-zero exit of the script is
# returned by make as 2; the last line gives the script's own code.
yubikey-sync: guard-not-root
	@py=python3; [ -x .venv/bin/python3 ] && py=.venv/bin/python3; \
	set -f; for s in $$SERIALS; do case "$$s" in *[!0-9]*) echo "yubikey-sync: SERIALS takes digits only (SERIALS=\"A B\")" >&2; exit 3;; esac; done; \
	apply=; case "$$APPLY" in ""|0) ;; 1) apply=--apply;; *) echo "yubikey-sync: APPLY takes 0, 1 or nothing (APPLY=1)" >&2; exit 3;; esac; \
	"$$py" -I scripts/yubikey-sync.py $$apply $$SERIALS; rc=$$?; \
	echo "yubikey-sync: exit $$rc (0 nothing to do or done, 1 steps pending/failed/declined, 2 could not check, 3 usage or no terminal, 130 interrupted)"; exit $$rc

# Owner, once per machine: shows the staged delegate-cron catalog and agent-swarm spec with sha256, then (after a typed yes)
# enables both, trusts KEY, applies their chunks without sudo and signs each with one touch.
# The one command: pull, check that what is about to be signed is what the todo item pins, sign. Recipe lines rather than
# prerequisites: they keep this order under -j, and each sub-make reads the Makefile that the pull brought. KEY defaults to
# ~/.ssh/id_ed25519_sk.pub and is taken from the command line only, never from the environment.
fleet-sign: guard-not-root
	@$(MAKE) --no-print-directory pull
	@$(MAKE) --no-print-directory fleet-hashes-check FLEET_CHECK_ARGS="--here --unpinned-ok"
	@$(if $(filter command line,$(origin KEY)),,KEY="$$HOME/.ssh/id_ed25519_sk.pub"; )py=python3; [ -x .venv/bin/python3 ] && py=.venv/bin/python3; "$$py" -I scripts/fleet-sign.py --key "$$KEY"

# Read-only: prints the catalog sha256 and swarm digest fleet-sign would show for the staging as it is now (same code path), and the fleet-post-sign line.
fleet-sign-preview: guard-not-root
	@py=python3; [ -x .venv/bin/python3 ] && py=.venv/bin/python3; "$$py" -I scripts/fleet-sign.py --preview

# No key, no touch. Checks out origin/main in a temporary worktree and compares its preview with the hashes in this machine's
# fleet-sign todo item. FLEET_CHECK_ARGS is fleet-sign's, and is taken from the command line only.
fleet-hashes-check: guard-not-root
	@py=python3; [ -x .venv/bin/python3 ] && py=.venv/bin/python3; "$$py" -I scripts/fleet-hashes-check.py --python "$$py" $(if $(filter command line,$(origin FLEET_CHECK_ARGS)),$(FLEET_CHECK_ARGS))

# No touch, no root. fleet-agents restages one of the owner's prepared agent sets (refused unless agent-swarm validate accepts it);
# fleet-ensure-on/off set agent_swarm_ensure_enabled in config.yml and apply agents_swarm. Signing stays with fleet-sign.
fleet-agents: guard-not-root
	@[ "$(origin CHOICE)" = "command line" ] && [ -n "$$CHOICE" ] || { echo "usage: make fleet-agents CHOICE=none|monitor|mac-setup|monitor+mac-setup [MACHINE=<this machine's agent_swarm_machine>]" >&2; exit 2; }
	@m=; [ "$(origin MACHINE)" = "command line" ] && m="$$MACHINE"; py=python3; [ -x .venv/bin/python3 ] && py=.venv/bin/python3; "$$py" -I scripts/fleet-agents.py agents --choice "$$CHOICE" --machine "$$m"

# No sudo, no touch, nothing signed or applied: scripts/accept-post-sign.py checks that fleet-sign's installs are what the owner was shown
# (CATALOG and SWARM are the two values fleet-sign printed). RUN=task adds one real run when every check passed. Needs the venv for --run.
fleet-post-sign: guard-not-root
	@[ "$(origin CATALOG)" = "command line" ] && [ "$(origin SWARM)" = "command line" ] || { echo "usage: make fleet-post-sign CATALOG=<sha256> SWARM=<digest> [RUN=task]  (fleet-sign prints this line)" >&2; exit 2; }
	@py=python3; [ -x .venv/bin/python3 ] && py=.venv/bin/python3; if [ "$(origin RUN)" = "command line" ]; then "$$py" -I scripts/accept-post-sign.py --expect-catalog "$$CATALOG" --expect-swarm "$$SWARM" --run "$$RUN"; else "$$py" -I scripts/accept-post-sign.py --expect-catalog "$$CATALOG" --expect-swarm "$$SWARM"; fi

fleet-ensure-on: guard-not-root
	@py=python3; [ -x .venv/bin/python3 ] && py=.venv/bin/python3; "$$py" -I scripts/fleet-agents.py ensure on

fleet-ensure-off: guard-not-root
	@py=python3; [ -x .venv/bin/python3 ] && py=.venv/bin/python3; "$$py" -I scripts/fleet-agents.py ensure off

# Read-only, no sudo, no touch: one report of every agent on both machines (this one live, the other from the shared notes store), its
# state, what it is doing and which are IDLE. Output is for the owner only: redirect it under ~/.local/state/agent-start/results, never commit it.
agents-report: guard-not-root
	@py=python3; [ -x .venv/bin/python3 ] && py=.venv/bin/python3; set --; [ "$(origin FORMAT)" = "command line" ] && [ "$$FORMAT" = json ] && set -- --json; [ "$(origin HTML)" = "command line" ] && [ -n "$$HTML" ] && set -- "$$@" --html "$$HTML"; [ "$(origin IDLE_HOURS)" = "command line" ] && [ -n "$$IDLE_HOURS" ] && set -- "$$@" --idle-hours "$$IDLE_HOURS"; "$$py" -I scripts/agents-report.py "$$@"

# The swarm side of the fleet after the touch, in a throwaway home with a fake agent-start, make and systemctl: starts nothing real.
rehearse-fleet: guard-not-root
	@py=python3; [ -x .venv/bin/python3 ] && py=.venv/bin/python3; "$$py" -I scripts/rehearse-fleet.py $(if $(filter-out 0,$(KEEP)),--keep)

# A private local page of the staged and installed scheduled jobs, rebuilt from those files on every run; OPEN=0: build only.
schedule-review: guard-not-root
	@py=python3; [ -x .venv/bin/python3 ] && py=.venv/bin/python3; "$$py" -I scripts/schedule-review.py
	@[ "$(OPEN)" = 0 ] || { opener=xdg-open; [ "$$(uname)" = Darwin ] && opener=open; "$$opener" "$$HOME/.local/state/schedule-review/index.html"; }
# Store the review agents' read-only GitHub token (fine-grained, github_pat_) in the vault: asked for with echo off, never
# printed or logged, a classic ghp_ token refused. With the shared vault active it is committed and pushed like vault-edit.
# Exit 3 from the helper: the vault already held it. Each machine then runs make apply CHUNK=agents NOSUDO=1.
gh-review-token: guard-not-root
	@python3 -I scripts/vault-lock.py -- sh -c 'vault=$$(bash scripts/vault-path.sh) || exit $$?; if scripts/vault-shared.sh active; then scripts/vault-shared.sh gh-review-token || exit $$?; else rc=$$?; [ $$rc -eq 3 ] || exit $$rc; \
	py=$$(command -v python3); "$$py" -I -c "import ansible" 2>/dev/null || py=.venv/bin/python3; \
	"$$py" -I scripts/vault-set-gh-review-token.py "$$vault"; rc=$$?; [ $$rc -eq 3 ] || [ $$rc -eq 0 ] || exit $$rc; fi'
	@echo "Next, on each machine: make apply CHUNK=agents NOSUDO=1 (one vault key touch)"

vault-status:
	@scripts/vault-shared.sh status
