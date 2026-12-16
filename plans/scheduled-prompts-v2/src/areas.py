"""File ownership for the three area prompts. One source: build.py renders it into the prompts and checks it.

Ordered: the first matching area owns a file. Patterns are regexes searched in "ls:<path>" (laptop-setup)
or "cs:<path>" (claude-skills). Text in each tuple: (prompt, area id, what it is, patterns).
"""

AT, BC, MS = "agent-tools", "build-checks", "machine-setup"

AREAS = [
    # ---- agent-tools: exists only because AI agents are used
    (AT, "scheduler-quota", "scheduled runs, lapse burner, quota and budget logging, fleet signing",
     [r"ls:.*(delegate-cron|delegate-lapse|delegate_cron|delegate_lapse|lapse-prompts|delegate-budget|delegate_budget|slot-watch|fleet-sign|fleet_sign|claude-queue|claude_queue|queue-repos|queue-poller|token-stats|personal2)"]),
    (AT, "session-launchers", "agent-start, agentd, agent-swarm, agent-getty, window layout for agents",
     [r"ls:.*(agent-start|agent_start|agentd|agent-swarm|agent_swarm|agent-getty|agent_getty|agent-layout|agent-fleet)"]),
    (AT, "state-tools", "handoff, wait, notes, deferred, todo-here, guides, credentials, temp cleanup, trust",
     [r"ls:.*(agent-handoff|agent-wait|agent-notes|agent_notes|agent-deferred|todo-here|todo_here|agent-guide|agent-cred|agent_cred|agent-tmp|agent_tmp|agent-review|agent-trust|agent_trust|agent-unsigned|agent-host-fda|agent-machines|agent-vault)"]),
    (AT, "guards-browser", "Claude hooks and guards, browser control, agent Chrome profile",
     [r"ls:.*(claude-ask|claude-background|claude-file-heredoc|browser|chrome-agents|chrome_agents|agents-chrome|codex-trailer)"]),
    (AT, "agent-setup", "Claude, Codex and Antigravity roles: settings, instructions, login tools, marketplace",
     [r"ls:roles/(claude|codex|antigravity)/", r"ls:roles/common/.*(agent_config|agent_trust|agent-config|agent-trust|agent-baseline)", r"ls:.*(agent-config|claude-json|claude-settings|claude-privacy|claude-project|claude-marketplace|marketplace_refresh|claude-instructions)",
      r"ls:molecule/shared/verify-(claude|codex)", r"ls:scripts/test-claude-", r"ls:\.claude/", r"ls:AGENTS\.md", r"ls:docs/(prompt-free-agents|prompts/)", r"ls:docs/handoff-"]),
    (AT, "skills-delegate", "claude-skills: delegate",
     [r"cs:skills/delegate/", r"cs:plans/delegate"]),
    (AT, "skills-peers-jira-notes", "claude-skills: peers, jira, notes",
     [r"cs:skills/(peers|jira|notes)/"]),
    (AT, "skills-reports", "claude-skills: work-summary, career-advocate, personal Jira triage",
     [r"cs:skills/(work-summary|career-advocate|personal-jira-triage)/", r"cs:plans/(work-summary|career|personal-jira)"]),
    (AT, "skills-cve", "claude-skills: CVE agent and CVE Jira triage",
     [r"cs:skills/(cve-agent|cve-jira-triage)/", r"cs:plans/cve"]),
    (AT, "skills-plugin", "claude-skills: plugin and marketplace manifests, hooks, CI, private store, repo files",
     [r"cs:"]),

    # ---- build-checks: would still be needed if the repo set up something else entirely
    (BC, "ci-workflows", "CI workflows, actions, repo automation and landing a PR",
     [r"ls:\.github/", r"ls:scripts/(pr-land|test-pr-land|test-workflow-guards)"]),
    (BC, "git-hooks-lint", "git hooks, linters, commit rules, secret scanning",
     [r"ls:\.githooks/", r"ls:scripts/verify-vault-(stub|history)", r"ls:\.(ansible-lint|gitleaks|gpg-enforcement|markdownlint|npmrc|yamllint|gitignore)", r"ls:commitlint", r"ls:scripts/(bootstrap-hooks|lint-markdown|gpg-policy|test-bootstrap-hooks|test-commit-message|test-gitleaks|test-hook|test-hooks|test-pre-push|secret-test)"]),
    (BC, "test-harness", "molecule scenarios, test runner, gate, machine lock, second worktrees",
     [r"ls:molecule/", r"ls:scripts/(run-tests|machine-lock|worktree-prep|test-machine-lock|test-worktree|test-venv|test-makefile|check-vars-sync)", r"ls:test-var-override"]),
    (BC, "supply-chain", "vendored collections, pinned Python and npm dependencies, checksum checks",
     [r"ls:collections-dist/", r"ls:(requirements|package|ansible\.cfg)", r"ls:scripts/(verify-collections|verify-vendor|test-collection|test-verify-collections|test-pinned|test-go-checksum)"]),
    (BC, "entry-guards", "playbook entry: Make targets, argument wrapper, pre-flight, input guards, checkout checks",
     [r"ls:Makefile", r"ls:(site|pre-flight)\.yml", r"ls:inventory/", r"ls:common/tasks/(config_ssti|pre_flight|become_probe)", r"ls:scripts/(verify-ansible-args|preflight|parse-config|pull\.|test-pull|test-ansible-input|test-critical|test-config-parser|test-checkout|test-module-args|test-keyless)"]),
    (BC, "repo-docs", "repo-wide docs and conventions: README, CLAUDE.md, SECURITY.md, design and plan docs",
     [r"ls:(README|CLAUDE|SECURITY|LICENSE)", r"ls:docs/(design-principles|multi-machine)"]),

    # ---- machine-setup: everything that changes or reads the machine for its owner (also the default)
    (MS, "system-hardening", "system role: hardening, firewall, sshd, USBGuard, power",
     [r"ls:roles/system/", r"ls:common/tasks/ssh_lockout", r"ls:scripts/(usb-add|test-usb-add|test-audit|test-kernel|test-pam|test-setuid|test-sshd|test-sysctl|test-chrony|test-rendered)"]),
    (MS, "vault-keys", "vault, YubiKeys, SSH keys and secret loading",
     [r"ls:.*(vault|yubikey|ssh-keys|ssh_keys|load_secrets|secret-vars)", r"ls:secrets/"]),
    (MS, "packages", "packages role and pinned binary downloads",
     [r"ls:roles/packages/", r"ls:.*(brew|dnf-package|packages-binaries|auto-updates|test-auto-updates)"]),
    (MS, "containers", "containers, distrobox and the container tier",
     [r"ls:roles/(containers|distrobox)/", r"ls:.*(distrobox|podman|git-lfs)"]),
    (MS, "shell-logins", "dotfiles, ssh config, logins, VPN, keyring, auto-apply",
     [r"ls:roles/(dotfiles|ssh|common)/", r"ls:group_vars/all/logins", r"ls:.*(logins|netbird|acli-session|gh-keyring|keyring|auto-apply|auto_apply|ssh-known|ssh_config|test-ssh)", r"ls:docs/password-migration", r"ls:scripts/(pw-migrate|test-pw-migrate)"]),
    (MS, "desktop-drive", "desktop, window managers, terminals, drive sync, Chrome bookmarks",
     [r"ls:roles/(desktop|drive_sync)/", r"ls:.*(aerospace|wallpaper|drive-sync|drive_sync|net-menu|chrome\.py|test-chrome\.py|macos-prompts)", r"ls:docs/(chrome\.md|chrome-bookmarks|house-foundation)", r"ls:.*(chrome-bookmarks|local_bookmarks)"]),
    (MS, "repos-notes-redhat", "git repos, notes, Red Hat and dnf repo roles, CSB detection",
     [r"ls:roles/(git_repos|notes|redhat|repos_dnf)/", r"ls:common/tasks/csb", r"ls:.*(git-repos|repos-dnf|csb-report|test-csb|repos\.yml|local_repos)"]),
    (MS, "machine-ops", "state, owner to-do, rollout, apply chunks, migration, backup, smoke tests, troubleshooting",
     [r"ls:"]),
]

# Never queued: generated, binary or historical. Tests and lock files are queued (tests after the code, see pick.py).
SKIP = [r".*(\.age|\.counts\.json)$", r"ls:collections-dist/", r".*:LICENSE$", r"ls:plans/", r"cs:plans/",
        r"ls:docs/handoff-", r".*/fixtures/"]
TESTS = [r"ls:scripts/test[-_]", r"cs:.*/tests?/", r".*/test_[^/]*\.py$", r".*/test\.sh$", r"ls:test-var-override"]

# security looks at the same files through its own six questions; a file may sit in several.
SECURITY = [
    ("agent-limits", "can a run, hook, sandbox or delegate fence be made to do more than allowed",
     [r".*(guard|sandbox|seatbelt|ghbroker|ghshim|delegate\.sh|delegate-cron\.py|delegate_cron|posture|settings|hooks\.json|agent-swarm\.py|claude-project-modes)",
      r".*(githooks|git-template-|gitleaks|agent-start|agentd|chrome-agents|chrome_agents|nobrowser)"]),
    ("secrets", "can the vault, a token or a key reach logs, argv, an untrusted process, a readable file or a commit",
     [r".*(vault|secret|token|agent-cred|yubikey|ssh-keys|load_secrets|logins|ci-login|private\.py|keyring)"]),
    ("input-guards", "can config, -e arguments, tags, environment or a repo file reach the privileged play or a shell",
     [r"ls:(Makefile|site\.yml|pre-flight\.yml)", r"ls:roles/ssh/tasks/", r"ls:common/tasks/(config_ssti|pre_flight)", r"ls:scripts/(verify-ansible-args|parse-config|preflight|pull\.)"]),
    ("lockout", "can a change leave the owner unable to log in, unlock or recover",
     [r".*(sshd|ssh_lockout|pam|usbguard|authorized|account_hardening|grub|authselect|kernel_modules|mounts)", r"ls:roles/ssh/"]),
    ("hardening", "does the system role deliver each protection it claims, on each platform", [r"ls:roles/system/"]),
    ("supply-chain", "unpinned or unverified downloads, actions, plugins and vendored code",
     [r"ls:roles/packages/", r"ls:\.github/", r"ls:scripts/(verify-collections|verify-vendor|bootstrap-hooks)", r".*marketplace",
      r".*(package-lock\.json|requirements[^/]*\.(lock|txt))$"]),
    # No pattern: pick.py files here whatever none of the above matches, so nothing is outside security's reach.
    ("other", "any file none of the areas above matches: whatever protection it carries", []),
]
