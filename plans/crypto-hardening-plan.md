# Cryptographic and Future-AI-Resistant Hardening Plan

<!-- markdownlint-disable MD013 -->

Phased hardening roadmap for `laptop-setup` across Linux (Fedora, RHEL CSB, Debian), macOS, containers/VMs, AI agent harnesses, YubiKey/vault workflows, and CI/CD. Ranges from fail-closed fixes and Harvest-Now-Decrypt-Later (HNDL) plugs (**P0**) to optional maximum-margin defenses (**P5**).

Design rules: [docs/design-principles.md](../docs/design-principles.md). Rollout & recovery: [docs/rollout-plan.md](../docs/rollout-plan.md), [docs/rollout-recovery.md](../docs/rollout-recovery.md).

---

Line numbers are as of writing and drift; find the code by name. Agents implement code and tests only: they never run provisioning that needs root or a YubiKey touch, nor the device, disk or history-rewriting commands below.

## 1. Threat Model and Invariants

### What AI-Driven Advances Accelerate

- **Classical & implementation cryptanalysis:** Faster search against `MD5`, `SHA-1`, `3DES`, `AES-128`, `RC4`, and unauthenticated CBC; ML-assisted cracking of weak KDFs (`EVP_BytesToKey(MD5)`, 10k-round PBKDF2, low-cost yescrypt); side-channel and traffic analysis (SMT cache timing, traffic fingerprinting, plaintext SNI/DNS correlation, Infineon ECDSA side channels such as EUCLEAK CVE-2024-45678).
- **Automated downgrade & supply-chain exploitation:** Stripping opportunistic DoT/DNSSEC or PQ KEX, abusing `rescue:` blocks that swallow checksum/assertion failures, hijacking same-UID SSH `ControlMaster` sockets, or tampering with unsigned auto-synced agent instructions and plugins.
- **Quantum R&D & HNDL:** Shor's algorithm breaks classical asymmetric primitives (`RSA`, `DSA`, `ECDSA`, `Ed25519`, `X25519`, `P-256/384/521`), exposing long-lived ciphertexts on GitHub (`vault-pass.age`, `chrome-bookmarks/*.age`), cloud storage, and captured traffic today.
  - Grover's bound halves symmetric and preimage margins (n -> n/2: 128-bit -> 64-bit, 160-bit -> 80-bit), while BHT reduces hash collision resistance from n/2 to n/3 quantum queries (256-bit -> ~85-bit, 512-bit -> ~171-bit). Maximum-margin posture prefers 256-bit AEAD and 512-bit dual-family hashes wherever supported.
- **Same-UID autonomous AI agents:** Agent CLIs run with `claude_default_mode: bypassPermissions`, `claude_sandbox_enabled: false`, `codex_approval_policy: never`, and `codex_sandbox_mode: danger-full-access` under the login UID (plus `remoteControlAtStartup` / `agent_getty_pairs` driven via web sessions without a YubiKey touch). Same-UID controls do not isolate a compromised agent.

### Non-Negotiable Repository Invariants

- **Default-preserving (`design-principles.md` §3):** Fail-closed bug fixes apply by default without breaking Molecule, CI, macOS, Debian, or CSB. Compatibility-, UX-, or performance-impacting hardening ships **opt-in** with undo steps in [docs/rollout-recovery.md](../docs/rollout-recovery.md).
- **CSB/IT compliance (`design-principles.md` §4, §5, §7):** Never overwrite IT-owned files (`wt0` zone, `chrony`, `99-dot.conf`, `/etc/dconf/profile/*` layers, RHEL CSB `sshd`/`PAM`/`auditd.conf`/`crypto-policies`/`dnf.conf`/`qemu.conf`). Never commit corporate CA hashes, internal hostnames, or host-specific weakness inventories to this public repo.
- **PATH precedence:** Never move `/usr/bin` ahead of `~/.local/bin` or Homebrew (breaks macOS FIDO2 SSH, Bash 5, Homebrew Python, and agent/distrobox wrappers); rely on `auditd` watches and P5.6 UID/VM isolation.
- **Chunk & sync invariants:** Keep shared-fact producers/consumers in the same chunk; keep [group_vars/all/vars.yml](../group_vars/all/vars.yml), [scripts/check-vars-sync.py](../scripts/check-vars-sync.py), [scripts/parse-config.py](../scripts/parse-config.py), [group_vars/all/rollout.yml](../group_vars/all/rollout.yml), `.sha256` baselines, and [scripts/smoke-test.sh](../scripts/smoke-test.sh) synchronized on every PR.

---

## 2. Target Cryptographic Toolchain Baseline (December 2026)

Single-source reference for version constraints, RFC limits, and platform caveats cited via `(§2)` below.

| Component | Target Capability | Key Constraint / Caveat |
| --- | --- | --- |
| **OpenSSH 10.2p1+** | `sntrup761x25519-sha512`, `mlkem1024nistp384-sha384`, `mlkem768x25519-sha256`, `chacha20-poly1305@openssh.com`, `aes256-gcm@openssh.com`, `hmac-sha2-512-etm@openssh.com` | `mlkem1024nistp384-sha384` needs >= 10.0; `RequiredRSASize` needs >= 9.1 (RHEL/Rocky 9 ship 8.7p1; parse `ssh -V` from `stderr` via Ansible `version('9.1', '>=')`), and `RequiredRSASize 4096` rejects Fedora's default 3072-bit `ssh_host_rsa_key` unless `HostKey /etc/ssh/ssh_host_ed25519_key` is set. Non-suffixed `ssh-mldsa44-ed25519` arrives in 10.6 (avoid incompatible 10.4 `@openssh.com`). On Fedora 10.2+, client `sk-*`-only `PubkeyAcceptedAlgorithms` breaks SSH via crypto-policies intersection. |
| **OpenSSL 3.5+ & `crypto-policies`** | TLS NamedGroups `X25519MLKEM768`, `SecP384r1MLKEM1024`, `SecP256r1MLKEM768`; `ML-DSA-{44,65,87}`; `SLH-DSA`; Fedora `FUTURE.pol` (256-bit AEAD TLS, RSA/DH >= 3072, zero SHA-1, `rpm-sequoia` ML-DSA) | `X448MLKEM1024` is EVP KEM-only, **not** an IANA TLS NamedGroup. Always put `X25519` first classically (`*X448` forces HRR on >99% of servers); put `SecP384r1MLKEM1024` first only in P5.3 (1,665 B key share -> MTU fragmentation + HRR). Setting `min_rsa_size > 3072` in a `.pmod` pushes GnuTLS to `ultra` (`RSA=8192, ECDSA=384, Ed25519=384` — breaking `chronyd` NTS-KE!) and breaks `OpenSSHServerGenerator.test_config()`, while OpenSSL `SECLEVEL` caps at 3 (3072-bit) and NSS emits `mlkem768x25519` only. |
| **`age` 1.3+ & `age-plugin-yubikey`** | Native `age-keygen -pq` (`ML-KEM-768 + X25519`); `age-plugin-yubikey v0.6.0+` adds `age1tagpq1...` (`ML-KEM-768 + P-256`; `age-plugin-tagpq` is a **symlink** to `age-plugin-yubikey` on `PATH`) + AES-192/256 PIV mgmt keys | `age` v1 symmetric file key is **128 bits**. v0.6.0 forbids mixing hybrid (`age1tagpq1...`) and classical recipients in one file, and old short `AGE-PLUGIN-YUBIKEY-1...` stubs cannot decrypt tagged recipients (requires atomic cutover + stub regeneration). Only P-256 is touch-gated; ML-KEM-768 seed is PIN-protected AES-256-GCM (`--pin-policy never` stores it in plaintext!). |
| **Tailscale & Mullvad** | Tailscale >= `1.106` adds automatic `ML-KEM-768 + Curve25519` WireGuard handshakes; Mullvad supports `quantum-resistant` (`ML-KEM-1024 + Classic McEliece`) and `daita` | Tailscale `< 1.106` peers stay on classical Curve25519. Mullvad is installed/started in `sys_baseline` ([roles/system/tasks/services.yml](../roles/system/tasks/services.yml)), not `packages`. |
| **Chrony 4.6–4.9** | `ntsaeads 15 30` (`15` = RFC 8915 `AEAD_AES_SIV_CMAC_256`, `30` = `AES-128-GCM-SIV`); `ntsrefresh` (default 4 weeks / `2419200` s) | Per RFC 5297, ID 15 splits its 256-bit key into two 128-bit AES keys (**both ID 15 and ID 30 have 128-bit symmetric security**; ID 17/31 are unsupported in 4.9). Preferring ID 15 gives RFC 8915 MTI + 128-bit synthetic IV (vs. 96-bit GCM-SIV nonce) with longer NTS cookies. `ntsaeads` requires chrony >= 4.6 (RHEL/Rocky 9 ship 4.5 -> probe via `chronyd -p`). |
| **`cryptsetup` 2.8+ & `fwupd` 2.1+** | LUKS2 `aes-xts-plain64` 512-bit, `argon2id`, 4K sectors, `--integrity-inline` (Linux 6.11+ NVMe DIF/PI); `fwupd` `[fwupd]` `OnlyTrusted`, `UriSchemes`, `P2pPolicy`, `TestDevices`, `OnlyTrustPostQuantumSignatures` | `cryptsetup` has no `--integrity-bitmap-mode`; `--integrity-inline` needs `nvme id-ns -H` metadata >= 64 B (`hmac-sha512`) or >= 32 B (`hmac-sha256`), and authenticated LUKS2 disables SSD TRIM/discards. On Fedora GRUB2, PCR 11 is all-zeros (use PCR 7+14 + PIN on GRUB2; reserve signed PCR 11 for UKI). RHEL/Rocky 9 ship `fwupd 1.9.x` (version-probe 2.1.9 keys); Debian `fwupd 2.0+` puts vendor remotes in `/usr/share/fwupd/remotes.d/`. |
| **Ansible Vault (`VaultAES256`)** | `AES-256-CTR + HMAC-SHA256` with **10,000 PBKDF2-HMAC-SHA256 rounds** | Safe only because `scripts/vault-shared.sh` generates 384-bit random passwords (`secrets.token_urlsafe(48)`). |
| **Systemd 259, Git 2.56+, Kerberos, NM, Firewalld** | `systemd-creds` (`--with-key=host+tpm2`), `journald` FSS (`Seal=yes`); `git` `fsckObjects=true` + `gpg.ssh.revocationFile`; MIT krb5 `includedir`; `firewalld 2.4+` policies | `journald` `Seal=yes` is inert until `journalctl --setup-keys` runs at console. `git` `gpg.ssh.revocationFile` **fails open** if the file is missing. MIT `krb5.conf.d` is **first-value-wins** (`00-*` beats `99-*`). NM `conf.d` requires `[device]` for `wifi.scan-rand-mac-address` and `[connection.<name>]` for `wifi-sec.pmf` / `connection.dns-over-tls=2` / `connection.dnssec=2` (active only with `dns=systemd-resolved`; `ipv4/ipv6.ignore-auto-dns` are per-profile `nmcli` properties). Vendored `ansible.posix.firewalld` (2.2.2) has no policy support; firewalld interfaces use `+` wildcards (not `*`). |

---

## 3. Execution Roadmap and PR Sequence

Implement in small, independently mergeable PRs (`docs/design-principles.md` §6), each passing focused `scripts/test-*.py` and `make gate`. Review **§11 Open Decisions** before starting blocked PRs.

| Phase | PRs & Blocking Dependencies | Posture | Scope Summary |
| --- | --- | --- | --- |
| **P0** | **PR-0a** (rescue/pins) -> **PR-0b** (Makefile/wrappers/SSH/backup/scripts) -> **PR-0c** (YubiKey/PQ vault/bookmarks; *Decision #2*) -> **PR-0d** (`transcrypt`; *depends on PR-0c + Decision #1*) | Safe fixes default; UX/compat opt-in | Fail-closed supply chain, parse-time env sanitization, HNDL plugs, `transcrypt` replacement |
| **P1** | **PR-1a** (OpenSSH), **PR-1b** (`FUTURE`/`ULTRA-PQ`/Debian TLS), **PR-1c** (Mullvad/Tailscale/firewall), **PR-1d** (Chrony/DoT/Kerberos/CA/OpenShift) | Safe defaults preserved; strict/PQ-only opt-in | Post-quantum & 256-bit transport across SSH, TLS, VPN, DNS, NTS, Kerberos |
| **P2** | **PR-2a** (yescrypt/GRUB/`pwquality`/`pam_u2f`), **PR-2b** (LUKS2/FileVault audits), **PR-2c** (`drive-sync` crypt + token/memory/clipboard) | Audits default; strict KDF/2FA/crypt opt-in | Strong KDFs, hardware MFA, FDE audits, plaintext credential & clipboard elimination |
| **P3** | **PR-3a** (`.gpg-enforcement`/CI/hooks; *prereq: owner hardware key rotation, Decision #4*), **PR-3b** (binaries/venvs/brew/DNF/Flatpak/gpg), **PR-3c** (containers/VMs), **PR-3d** (agent sync/queue/plugins/allowlists; *strict sync after PR-3a*) | Fail-closed checks default; strict policies opt-in | Repo signing, CI/hook hardening, package/container/VM & agent orchestration integrity |
| **P4** | **PR-4a** (`journald` FSS/`auditd`/AIDE), **PR-4b** (sysctl/coredumps/mounts/modprobe/firmware/bolt/USBGuard/dconf/NM/polkit/Debian), **PR-4c** (Chrome/Firefox/macOS) | Safe watches/audits default; disruptive toggles opt-in | OS kernel, audit/FSS, hardware bus, browser PQ policies, macOS & Debian parity |
| **P5** | Standalone opt-in PRs per control (**P5.1–P5.7**; *Decision #5*) | **100% Opt-In** | Dual 512-bit hashes, cascaded crypto, TLS 1.3-only, RNG/SMT/hibernation, UKI/PCR 11, agent UID/VM isolation |

---

## 4. Phase 0 (P0) — Fail-Closed Fixes, Env Hardening, and Live HNDL Plugs

### P0.1 (PR-0a) Fail-Closed Supply-Chain Rescue, Binary Pinning, and Go Checksums

**Chunks:** `packages`, `distrobox`, `agents`

- **Default:**
  - **Fail-closed `rescue:` blocks (12 paths):** Move all `SECURITY assert` tasks **outside** `rescue:` (matching [roles/claude/tasks/browser.yml](../roles/claude/tasks/browser.yml) `:136-173`). Inside `rescue:`, fail closed by default and warn **only** on an explicit allowlist of transient network errors (DNS, connection refused/reset, timeout, HTTP 5xx; never TLS/certificate, checksum, `EINTEGRITY`, `tar`, or assertion failures):
    - [roles/packages/tasks/install_binary.yml](../roles/packages/tasks/install_binary.yml), [roles/packages/tasks/install_tarball.yml](../roles/packages/tasks/install_tarball.yml), [roles/packages/tasks/install_kubectl_upstream.yml](../roles/packages/tasks/install_kubectl_upstream.yml), [roles/packages/tasks/install_oc_opm.yml](../roles/packages/tasks/install_oc_opm.yml) (both blocks), [roles/packages/tasks/install_krew.yml](../roles/packages/tasks/install_krew.yml), [roles/packages/tasks/install_standalone_binaries.yml](../roles/packages/tasks/install_standalone_binaries.yml) (`cosign` upgrade).
    - [roles/codex/tasks/main.yml](../roles/codex/tasks/main.yml), [roles/antigravity/tasks/main.yml](../roles/antigravity/tasks/main.yml), [roles/claude/tasks/main.yml](../roles/claude/tasks/main.yml) (`csb_rhel` block), [roles/claude/tasks/browser.yml](../roles/claude/tasks/browser.yml) (`npm ci` block).
    - [roles/distrobox/tasks/container-provision.yml](../roles/distrobox/tasks/container-provision.yml) (`oc` `rescue:` `:106-123` and `golangci-lint`'s `failed_when: false`; check the file's other `rescue:` blocks, such as `subctl`'s).
  - **Pin `antigravity` & `distrobox` binaries:** Commit full pinned GCS tarball URLs (version + opaque build ID, bypassing the rolling-latest Cloud Run manifest) + per-platform `antigravity_sha512_*` in [roles/antigravity/defaults/main.yml](../roles/antigravity/defaults/main.yml). Pin `distrobox_oc_sha256` in [roles/distrobox/defaults/main.yml](../roles/distrobox/defaults/main.yml) (synced to `packages_oc_sha256`), pin `GOPROXY`, and set `GOPRIVATE: "{{ dotfiles_goprivate | default('') }}"` (never `omit`).
  - **Go checksum & `subctl` input validation:** Add `honnef.co`, `google.golang.org`, `go.uber.org`, `go.etcd.io`, `go.opentelemetry.io`, `gitlab.com`, `cel.dev`, and `dario.cat` to `PUBLIC_PROJECT_HOSTS` in [roles/packages/filter_plugins/go_checksum.py](../roles/packages/filter_plugins/go_checksum.py) and [roles/distrobox/filter_plugins/go_checksum.py](../roles/distrobox/filter_plugins/go_checksum.py). Regex-validate `item.version`/`item.suffix` in [roles/packages/tasks/install_subctl_versions.yml](../roles/packages/tasks/install_subctl_versions.yml) (`:27,56-57,61,122,140,153-154`).
  - **File hygiene & proxy preservation:** Verify `0600`/non-symlink on `~/.config/claude-code-vertex/env.sh` ([roles/claude/tasks/main.yml](../roles/claude/tasks/main.yml) `:257-270`). Prefer `stat` + checksum verification over running `--version` on unverified binaries in `install_binary.yml` and `install_macos_source_build.yml`. Preserve `HTTP_PROXY`/`HTTPS_PROXY` when `network_proxied | bool`.
- **Opt-In:** `claude_disable_autoupdater: false` / `antigravity_disable_autoupdater: false` (`DISABLE_AUTOUPDATER=1`); opt-in proxy-stripping when `not network_proxied | bool`.
- **Verify:** [scripts/test-go-checksum.py](../scripts/test-go-checksum.py), [scripts/test-critical-assertions.py](../scripts/test-critical-assertions.py), `molecule/packages-binaries`.

### P0.2 (PR-0b) Parse-Time Env Sanitization, Session Guards, `backup.sh`, `dconf` Profile, and Script Injection

**Chunks:** `dotfiles`, `repos`, `sys_baseline`, `scripts/`, `Makefile`

- **Default:**
  - **`Makefile` parse-time `unexport` ([Makefile](../Makefile)):** Move `unexport` **above line 43** (right after `override SHELL := /bin/bash`, before `$(shell ...)` calls — closes live parse-time `BASH_ENV` execution; GNU Make before 4.4, including macOS's 3.81, may not apply `unexport` to `$(shell ...)`, so test there or scrub the environment inside each call).
    - Unconditionally `unexport` shell, TLS, Git, and runtime vars (`BASH_ENV`, `ENV`, `SHELLOPTS`, `BASHOPTS`, `PS4`, `IFS`, `OPENSSL_CONF`, `OPENSSL_ENGINES`, `OPENSSL_MODULES`, `SSLKEYLOGFILE`, `SSL_CERT_FILE`, `SSL_CERT_DIR`, `REQUESTS_CA_BUNDLE`, `CURL_CA_BUNDLE`, `CURL_HOME`, `GIT_CONFIG_GLOBAL`, `GIT_CONFIG_SYSTEM`, `GIT_CONFIG_COUNT`, `GIT_CONFIG_PARAMETERS`, `GIT_SSH`, `GIT_SSH_COMMAND`, `GIT_EXEC_PATH`, `PERL5OPT`, `RUBYOPT`).
    - Expand dangerous prefixes **unconditionally** (so `make LD_PRELOAD=...` cannot bypass via CLI): `$(foreach _v,$(filter LD_% DYLD_% npm_config_% NPM_CONFIG_% PIP_% PYTHON%,$(.VARIABLES)),$(eval unexport $(_v)))`. Allow `command line` origin **only** for `VAULT_%`, `SECRETS_%`, and `YUBIKEY_WAIT` (preserves `YUBIKEY_WAIT=600 make ...`): `$(foreach _v,$(filter VAULT_% SECRETS_% YUBIKEY_WAIT,$(.VARIABLES)),$(if $(filter command line,$(origin $(_v))),,$(eval unexport $(_v))))`. Defer `unexport SKIP_GPG_VERIFY` to PR-3a so `linting.yml:54` stays green until `.gpg-enforcement` flips.
  - **Ansible wrapper ([scripts/verify-ansible-args.sh](../scripts/verify-ansible-args.sh)):**
    - Also unset macOS `DYLD_*`, `SSLKEYLOGFILE`, `OPENSSL_ENGINES`, `OPENSSL_MODULES`, `CURL_SSL_BACKEND`, `HOSTALIASES`, `RES_OPTIONS`, `PERL5*`, `RUBY*`, `AWKPATH`, `GCONV_PATH`, `LOCPATH`.
    - Reject CLI `--become-method`, `--become-user`, `--become-password-file`/`--become-pass-file`, `--connection-password-file`, and `-c`/`--connection` (except the wrapper's own `--become-password-file=-` rewrite); move `--syntax-check` `SKIP_GPG_VERIFY=1` gating (`:496-501`) into the `ansible-playbook` pre-`--` scan (`:546-568`).
    - Re-run `verify-collections.sh` after the interactive become prompt (`:611` vs `:670`); resolve vault path via [scripts/vault-path.sh](../scripts/vault-path.sh); regenerate `Makefile.sha256` and `scripts/verify-ansible-args.sh.sha256`.
  - **SSH `ControlMaster` & `config.local` ([roles/dotfiles/templates/ssh_config.j2](../roles/dotfiles/templates/ssh_config.j2)):**
    - Add `ControlMaster no` on `Host gh gist github.com gist.github.com`; add `HostKeyAlgorithms ssh-ed25519` on `_ts_hosts` (and `StrictHostKeyChecking yes` on `_ts_hosts` **only** when seeded in `_seeded` via `ssh_work_keyscan_hosts` or a new `ssh_tailscale_keyscan_hosts`, preserving `test-rendered-configs.py:255`).
    - Pin `ProxyCommand none` and `ProxyJump none` on the managed `github.com`/`_ts_hosts` blocks, and pin `PermitLocalCommand no` and `KnownHostsCommand none` in `Host *` before `Include ~/.ssh/config.local` (preserving `ProxyJump` in `config.local`).
  - **GitHub token scopes ([scripts/github-ssh-keys.sh](../scripts/github-ssh-keys.sh)):** Drop **all** scopes added in `need[]` (`admin:public_key` and `admin:ssh_signing_key`) on exit via `gh auth refresh --remove-scopes` (keeping Bash 3.2 `${need[@]+"${need[@]}"}` empty-array guarding); warn if `admin:public_key` is already held.
  - **Backup staging ([scripts/backup.sh](../scripts/backup.sh)):** Set `ulimit -c 0`; stage temp files in `/run/user/$UID` on Linux when verified as a non-symlink user-owned `0700` dir (portable Bash 3.2 `stat -c %a` vs `stat -f %Lp`), falling back to `mktemp -d` (`0700`) under `$TMPDIR` on macOS/headless; include missing macOS LaunchAgents.
  - **`dconf` profile guard ([roles/system/tasks/dconf.yml](../roles/system/tasks/dconf.yml)):** Deploy `/etc/dconf/profile/{user,gdm}` **only** when absent and `not csb_detected`; otherwise assert/warn that `system-db:local`/`gdm` is present without overwriting IT layers.
  - **Shell, git & migration script fixes:**
    - Quote `$cfg` in `kenv()` ([roles/dotfiles/templates/zshrc.j2](../roles/dotfiles/templates/zshrc.j2) `:429-440`); tighten `claude_check_base_url()` regex and mirror in [roles/dotfiles/templates/bashrc.j2](../roles/dotfiles/templates/bashrc.j2).
    - Pass `-c core.fsmonitor=false -c core.sshCommand=ssh` and neutralize smudge/`diff.external` filters in [roles/git_repos/tasks/main.yml](../roles/git_repos/tasks/main.yml), [roles/dotfiles/tasks/main.yml](../roles/dotfiles/tasks/main.yml), [scripts/pull.sh](../scripts/pull.sh), and [scripts/migration-inventory.py](../scripts/migration-inventory.py) (`:41-46`); remove latent `accept_newhostkey: true` (`roles/git_repos/tasks/main.yml:296`).
    - Move [roles/dotfiles/files/git-gh-credential](../roles/dotfiles/files/git-gh-credential) and [roles/dotfiles/files/git-template-pre-push](../roles/dotfiles/files/git-template-pre-push) to `roles/dotfiles/templates/*.j2` (switching `roles/dotfiles/tasks/main.yml:339,343` to `ansible.builtin.template` and updating `test-rendered-configs.py:353,386` + `test-pre-push.py`), templating `dotfiles_github_user` at provision time and blocking force-pushing or deleting `main`/`master` (`_lsha == 0000...`).
- **Opt-In:**
  - `dotfiles_ssh_controlmaster_tailscale: true` (`false` disables `ControlMaster` on `_ts_hosts`/`Host *`); `dotfiles_ssh_host_star_disable_proxy: false` (`ProxyCommand none` / `ProxyJump none` in `Host *`).
  - `dotfiles_git_ssh_only_repos: []` (exempts listed owner repos such as `laptop-setup`/`laptop-secrets` from `gitconfig.j2`'s HTTPS `gh`-OAuth rewrite so pushes require YubiKey SSH touch, paired with GitHub Rulesets on `main`).
  - `dotfiles_git_gitleaks_strict: false` in [roles/dotfiles/files/git-template-pre-commit](../roles/dotfiles/files/git-template-pre-commit) (keeps warn-and-continue default for `make minimal`/`make offline`/`test-drive-sync.py`).
  - `scripts/backup.sh --encrypt` / `BACKUP_ENCRYPT=1` (streams backups into a `0600` PQ `age` archive + SHA-512 manifest requiring >= 2 recipients + offline decrypt instructions in `rollout-recovery.md`; auto-enabled only when an explicit recipients file is configured, §11 Decision #3) and optional `age` encryption for `migration-inventory.py` / [scripts/workstation-audit.py](../scripts/workstation-audit.py) (both already write `0600` via `O_CREAT | O_EXCL`).
- **Verify:** New smoke check `dconf-profile`; [scripts/test-ansible-input-guards.py](../scripts/test-ansible-input-guards.py), [scripts/test-hook-baselines.py](../scripts/test-hook-baselines.py), [scripts/test-pre-push.py](../scripts/test-pre-push.py), [scripts/test-drive-sync.py](../scripts/test-drive-sync.py), [scripts/test-pull.py](../scripts/test-pull.py), [scripts/test-vault-path.py](../scripts/test-vault-path.py).

### P0.3 (PR-0c) Post-Quantum `age` Vault/Bookmarks, End TDES Downgrade, and YubiKey Hygiene

**Chunks:** `packages`, `scripts/`, `chrome-bookmarks/` (Decision #2 for bookmark repo move)

- **Default:**
  - **Upgrade `age-plugin-yubikey` -> `v0.6.0+`:** Pin SHA-512 on Linux ([roles/packages/defaults/main.yml](../roles/packages/defaults/main.yml) `:232-235`), create the **`age-plugin-tagpq` symlink** pointing to `age-plugin-yubikey` on `PATH` (§2), and verify Homebrew version >= `0.6.0` on macOS.
  - **End TDES downgrade & block `--no-pin` PQ leak ([scripts/vault-shared.sh](../scripts/vault-shared.sh)):** Remove the TDES downgrade (`:514-519`), letting v0.6.0 natively set PIN-protected AES-192 on fw >= 5.7 (or gating `ykman piv access change-management-key -a AES256 --protect` on fw >= 5.4). Remove/reject `--no-pin` (`--pin-policy never`, `:522-525`) for `age1tagpq1...` enrollment (§2). Enforce non-default 8+ char PIV PIN and PUK.
  - **Atomic PQ cutover (v0.6.0 forbids mixed hybrid + classical recipients, §2):**
    - Update `yubikey-lib.sh`, `vault-shared.sh`, and `chrome-bookmarks-{backup,install,curated}.py` parsers/regexes for ~1,900-char `age1tagpq1...` recipients and `tagpq` stanzas (`chrome-bookmarks-backup.py` currently hardcodes `age1yubikey1`, `piv-p256`, and `{20,200}` length).
    - Upgrade `age-plugin-yubikey >= 0.6.0` + `age-plugin-tagpq` on **all** machines *before* cutover (`vault-pull`/cutover assert both exist before replacing local files, preventing multi-machine vault decryption deadlock; document manual binary recovery for dormant boxes).
    - Add a cutover command in `vault-shared.sh` enrolling `age1tagpq1...` slots on all YubiKeys (allowing `-t tag` only pre-cutover, requiring PIV PIN + PUK offline escrow confirmation), regenerating `~/.config/laptop-setup/age-identities` (not `yubikey-identities.txt`), verifying decrypt with **>= 2 distinct YubiKeys** + explicit confirmation of any dropped prior recipients, then atomically replacing `recipients` and re-encrypting `vault-pass.age` and bookmarks ([chrome-bookmarks/recipients](../chrome-bookmarks/recipients), [scripts/chrome-bookmarks-backup.py](../scripts/chrome-bookmarks-backup.py), [scripts/chrome-bookmarks-curated.py](../scripts/chrome-bookmarks-curated.py)).
  - **YubiKey EUCLEAK hygiene & vault floor:** Add `make yubikey-audit` checking `ykman info` firmware >= `5.7.0` (CVE-2024-45678), disabled unused NFC (`ykman config nfc --disable-all`) and OTP slots, and configuration lock code (`ykman config set-lock-code`). The audit only reports; device changes are the owner's, at the console, and **never touch OTP slot 2** until the shared vault opens with at least two keys and no machine uses the legacy helper (its vault password comes from that slot). Unit-test `new_password()`'s 384-bit entropy floor (`vault-shared.sh:186`) in [scripts/test-vault-shared.py](../scripts/test-vault-shared.py); deprecate legacy 160-bit HMAC-SHA1 path ([scripts/setup-yubikeys.sh](../scripts/setup-yubikeys.sh)).
- **Opt-In:** External private bookmarks store path (`CHROME_BOOKMARKS_STORE` in `Makefile` and `scripts/chrome-bookmarks-*.py`) to move `chrome-bookmarks/*.age` out of this public repo into `laptop-secrets` (Decision #2).
- **Verify:** New smoke check `yubikey-eucleak-firmware` (`PASS "not applicable"` when no YubiKey present); [scripts/test-vault-shared.py](../scripts/test-vault-shared.py), [scripts/test-yubikey-lib.py](../scripts/test-yubikey-lib.py).

### P0.4 (PR-0d) Replace `transcrypt` (1-Round MD5 KDF + Unauthenticated AES-256-CBC)

**Chunks:** `repos` (`roles/notes`), `packages` (binary build or `sops` if Option B); *depends on PR-0c + Decision #1*

- **Gap:** [roles/notes/tasks/main.yml](../roles/notes/tasks/main.yml) (`:131-148`) invokes `transcrypt 2.3.2` (`openssl enc -aes-256-cbc -md MD5`: 1-iteration MD5 KDF, unauthenticated CBC, deterministic salt leaking equality across commits, plaintext password in `.git/config`).
- **Default (when `notes_enabled: true`):**
  - **Option A (Recommended — cross-platform static Go binary):** Hoist `notes_enabled` to `group_vars/all/vars.yml` (+ `check-vars-sync.py`) so `packages` builds `/usr/local/bin/notes-crypt` (`become: true`, `tags: [become]` on Linux) or `~/.local/bin/notes-crypt` (on macOS, gated on `packages_install_binaries`) offline via committed `vendor/` (`go build -mod=vendor` using `golang.org/x/crypto/chacha20poly1305` + `hkdf`) or pure Go 1.24+ stdlib (`crypto/hkdf` + 192-bit salt + `AES-256-GCM`, zero external modules; install `golang` on personal hosts when `notes_enabled: true`).
    - Wrap a single random **256-bit** repo key to `laptop-secrets/recipients` (**>= 2 keys**, rotated with `vault-add-key`/`vault-remove-key`), unwrapping once per session into Linux `keyctl` / `/run/user/$UID` (`0700` tmpfs) or macOS Keychain (`security` CLI + `notes-crypt lock`) — one touch/session, zero secret in `.git/config`.
    - Encrypt each Markdown file with 256-bit AEAD (`XChaCha20-Poly1305` or per-file HKDF `AES-256-GCM`), binding the repo-relative path as AEAD AAD to prevent cross-file blob swaps.
    - Have `clean` compare working-tree plaintext against decrypted `HEAD` (with unborn-`HEAD`/missing-blob fallback) and re-emit the `HEAD` ciphertext unchanged when equal, preserving IND-CPA without Git status churn.
  - **Option B:** Expand `sops` installation ([roles/packages/tasks/install_standalone_binaries.yml](../roles/packages/tasks/install_standalone_binaries.yml) `:27-31`) to both `work` and `personal` profiles and wrap notes as structured SOPS + `age-pq` files (note touch-UX unless paired with cached touch or session key).
  - Register the new binary path in `FIXED_EXECUTABLE_KEYS` ([scripts/parse-config.py](../scripts/parse-config.py) `:65-69`) and [SECURITY.md](../SECURITY.md); require verified decrypt on >= 2 YubiKeys plus an encrypted local `git bundle` backup before the owner force-pushes an orphan branch to purge old MD5+CBC history.
- **Opt-In:** `notes_legacy_transcrypt: false` temporary fallback during migration.
- **Verify:** Updated smoke check `notes-transcrypt` ([scripts/smoke-test.sh](../scripts/smoke-test.sh) `:2376-2400`).

---

## 5. Phase 1 (P1) — Post-Quantum and 256-Bit Transport Everywhere

### P1.1 (PR-1a) OpenSSH (Server, Client, Agent, Keygen, Keyscan)

**Chunks:** `sys_remote_access`, `ssh_client`, `dotfiles`, `desktop`, `agents`

- **Default:**
  - **PQ KEX with capability probing:** Prefer `sntrup761x25519-sha512,mlkem1024nistp384-sha384,mlkem768x25519-sha256` ahead of classical fallbacks in [group_vars/all/vars.yml](../group_vars/all/vars.yml) (`:156-166`). Capability-probe `ssh -Q kex` in [roles/system/tasks/sshd.yml](../roles/system/tasks/sshd.yml) and upgrade [roles/dotfiles/tasks/main.yml](../roles/dotfiles/tasks/main.yml) (`:700-712`) to per-algorithm list filtering (mirroring macOS [roles/desktop/tasks/main.yml](../roles/desktop/tasks/main.yml) `:763-789`) so RHEL/Rocky 9 / OpenSSH `< 10.0` never fail `sshd -t` (§2).
  - **Server directives ([roles/system/templates/sshd-hardening.conf.j2](../roles/system/templates/sshd-hardening.conf.j2), [roles/desktop/templates/sshd-macos.conf.j2](../roles/desktop/templates/sshd-macos.conf.j2)):**
    - Drop `hmac-sha2-256-etm@openssh.com` (keep `hmac-sha2-512-etm@openssh.com`); add `CASignatureAlgorithms ssh-ed25519,sk-ssh-ed25519@openssh.com`, `AuthorizedKeysCommand none`, `AllowStreamLocalForwarding no`, `GatewayPorts no`, `PermitTunnel no`, `PermitUserRC no`, and `StrictModes yes`.
    - Add `HostKey /etc/ssh/ssh_host_ed25519_key` paired with version-gated `RequiredRSASize 4096` (OpenSSH >= 9.1, §2) **only when `/etc/ssh/ssh_host_ed25519_key` exists** (prevents `sshd -t` failures on Fedora's default 3072-bit `ssh_host_rsa_key` and on fresh containers before host-key generation at `sshd.yml:16`).
    - Extend `sshd.yml`'s unit drop-in purge (`:154-172`) to `ssh.service.d`, `sshd.socket.d`, and `ssh.socket.d`.
  - **Client, keygen & keyscan:** Add `RekeyLimit 512M 30m` (`dotfiles_ssh_rekey_limit`) to `ssh_config.j2`; raise FIDO2 PIN floor in [scripts/ssh-keys.sh](../scripts/ssh-keys.sh) (`:48-55`) from 6 -> 8 chars (configurable); require `-a 256`+ bcrypt rounds for software SSH keys; prefer `ed25519` over `ecdsa` in [roles/ssh/tasks/keyscan_host.yml](../roles/ssh/tasks/keyscan_host.yml); capability-probe non-suffixed `ssh-mldsa44-ed25519` (§2); document `mosh`'s static `AES-128-OCB` (use inside Tailscale >= 1.106 or prefer pure PQ `ssh` + `tmux`).
- **Opt-In:**
  - **Server (`sshd`):** `ssh_kex_pq_only: false` (capability-probed; strips classical-only KEX from `sshd` and `_ts_hosts`, preserving `molecule/shared/verify-common.yml:132-142` and macOS intersection checks); `ssh_pubkey_hardware_only: false` (**server only**, mirrored in `vars.yml` + `check-vars-sync.py`, §2); `ssh_remove_unused_hostkeys: false` (masks `sshd-keygen@{rsa,ecdsa}.service` and removes unused `/etc/ssh/ssh_host_{rsa,ecdsa}_key*`).
  - **Client crypto/key toggles (`Host *`):** `dotfiles_ssh_client_pq_only: false`, `dotfiles_ssh_client_required_rsa_size` (4096), `dotfiles_ssh_client_ca_ed25519_only: false`, `ssh_work_keyscan_require_pin: false` (fail closed on unpinned `ssh_work_keyscan_hosts`).
  - **Client auth/UX toggles:** `dotfiles_ssh_client_disable_gssapi: false` (preserves work Kerberos SSO), `dotfiles_ssh_client_update_host_keys` (`no` default; `ask` opt-in), `dotfiles_ssh_macos_use_keychain: true`.
  - **SSH agent provider lock:** `dotfiles_ssh_agent_no_providers: false` (`-P ""` on [roles/dotfiles/templates/ssh-agent.service.j2](../roles/dotfiles/templates/ssh-agent.service.j2), and `<string>-P</string><string></string>` appended **after** `-t <timeout>` in [roles/dotfiles/templates/ssh-agent.plist.j2](../roles/dotfiles/templates/ssh-agent.plist.j2) so `$3` stays the socket path; sync var into [roles/claude/tasks/main.yml](../roles/claude/tasks/main.yml) `:673-674`, `vars.yml`, and `check-vars-sync.py`; built-in `libfido2` works cleanly).
- **Verify:** New smoke check `ssh-pq-kex-only`; updated `sshd-algorithms` (`scripts/smoke-test.sh:2907`) and `macos-remote-access` (warn if `/usr/sbin/sshd` lacks PQ KEX); [scripts/test-sshd-template.py](../scripts/test-sshd-template.py), [scripts/test-rendered-configs.py](../scripts/test-rendered-configs.py), [scripts/test-ssh-known-hosts.py](../scripts/test-ssh-known-hosts.py).

### P1.2 (PR-1b) System-Wide Crypto Policies (`FUTURE`, `ULTRA-PQ`, Debian OpenSSL)

**Chunks:** `sys_remote_access` (`roles/system/tasks/sshd.yml` or dedicated `crypto_policy.yml`)

- **Default:** Keep `system_crypto_policy_target: DEFAULT:NO-SHA1` ([roles/system/defaults/main.yml](../roles/system/defaults/main.yml) `:435`) so RSA-2048 third-party RPM keys, corporate endpoints, and `molecule/shared/verify-dnf.yml:529-532` keep passing.
- **Opt-In:**
  - **`FUTURE` & `FUTURE:ULTRA-PQ`:** Add a pre-flight `rpm -qa gpg-pubkey` RSA key-size warning before switching. Ship `/etc/crypto-policies/policies/modules/ULTRA-PQ.pmod`: `group = MLKEM768-X25519 P384-MLKEM1024 P256-MLKEM768 X25519 SECP384R1 SECP521R1 X448 SECP256R1`, `cipher = -CAMELLIA-*` (inherits `FUTURE.pol`'s 3072-bit RSA/DH floor so GnuTLS stays on `high` for `chronyd` NTS-KE and `OpenSSHServerGenerator.test_config()` passes, §2). Trigger `update-crypto-policies --set` whenever `ULTRA-PQ.pmod` changes (not only when target name changes, `sshd.yml:342-357`). *(Category-5-first and `NO-TLS12.pmod` live in P5.3.)*
  - **Debian OpenSSL (`system_debian_openssl_hardening: false`):** Manage `/etc/ssl/openssl.cnf` via the 3-level chain (`openssl_conf = openssl_init` -> `[openssl_init] ssl_conf = ssl_sect` -> `[ssl_sect] system_default = system_default_sect` -> `[system_default_sect]`, preserving Debian providers) with `Groups = *?X25519MLKEM768:?SecP384r1MLKEM1024:?SecP256r1MLKEM768/*X25519:secp384r1:secp521r1:X448:secp256r1`, `Ciphersuites = TLS_AES_256_GCM_SHA384:TLS_CHACHA20_POLY1305_SHA256`, `MinProtocol = TLSv1.2`, `CipherString = DEFAULT@SECLEVEL=3` (§2).
- **Verify:** Updated smoke check `crypto-policy` (`scripts/smoke-test.sh:2838`, validating against configured `system_crypto_policy_target`); `molecule/fedora`, `molecule/debian`.

### P1.3 (PR-1c) VPN Post-Quantum, Traffic-Analysis Defense, and Firewall Segmentation

**Chunks:** `sys_baseline`, `sys_remote_access`, `packages`, `redhat`

- **Default:**
  - **Mullvad (`sys_baseline`, [roles/system/tasks/services.yml](../roles/system/tasks/services.yml)):** After `mullvad-daemon` starts (guarded on `profile == 'personal'`, `not csb_detected`, `not system_is_container`, `not ansible_check_mode`), wait for `/var/run/mullvad-vpn` via a bounded retry (`mullvad tunnel get`, `retries: 10`, `delay: 1`), then idempotently run `mullvad tunnel set quantum-resistant on` and `mullvad tunnel set daita on` (gating `changed_when` on `mullvad tunnel get`, §2).
  - **Tailscale & Corporate VPNs:** Audit Tailscale version >= 1.106 (§2); in [roles/redhat/tasks/main.yml](../roles/redhat/tasks/main.yml) (`:39-75`), audit NetBird ML-KEM PQ support, `/etc/netbird/config.json` `0600`, `--allow-server-ssh=false`, and AEAD-only TLS 1.3/IKEv2 on OpenVPN/GlobalProtect.
- **Opt-In:**
  - `system_mullvad_multihop: false` (`sys_baseline`); `system_ssh_allow_lan: true` (`false` = VPN-only inbound SSH); `packages_tailscale_operator: ''` (removes passwordless agent control over Tailscale).
  - **`system_tailscale_firewall_zone: trusted`** (shared in `vars.yml` + `check-vars-sync.py`, honored by both `sys_remote_access` and [roles/packages/tasks/main.yml](../roles/packages/tasks/main.yml) `:318-325` via a shared zone-creation task so `packages` running first never hits `INVALID_ZONE` and never reverts `tailscale0` to `trusted`): create `vpn-tailscale` with `permanent: true` only (`target: DROP` + `ssh_port/tcp` + configured ports), run a **synchronous `firewall-cmd --reload`**, then migrate `tailscale0` bidirectionally via `--change-interface` (preventing `ZONE_CONFLICT` in either direction); keep `wt0` strictly `not csb_detected` and document offline rollback (`firewall-cmd --permanent --zone=trusted --change-interface=tailscale0 && firewall-cmd --permanent --delete-zone=vpn-tailscale && firewall-cmd --reload`).
- **Verify:** New smoke checks `mullvad-pq`, `mullvad-daita` (under `sys_baseline.verify`, `PASS "not applicable"` when absent), `tailscale-pq-version`; updated `tailscale-trusted-zone`, `firewall-tailscale-permanent`, and `firewall-tailscale-zone` (`scripts/smoke-test.sh:1083-1096,2662-2667`, reading `system_tailscale_firewall_zone`); update `test-rollout.py:256-270`.

### P1.4 (PR-1d) Chrony NTS, Strict DoT/DNSSEC, Kerberos, and CA / OpenShift TLS

**Chunks:** `sys_time_dns`, `sys_remote_access`, `sys_optional`, `dotfiles`, `desktop`

- **Default:**
  - **Chrony NTS ([roles/system/templates/chrony-nts.conf.j2](../roles/system/templates/chrony-nts.conf.j2), [roles/system/tasks/chrony.yml](../roles/system/tasks/chrony.yml)):** Probe `chronyd -p -f /dev/null -- "ntsaeads 15"` (§2); expose `system_chrony_nts_aead: "30 15"` (opt-in `"15 30"` / `"15"` per §2); set `ntsrefresh 86400`, explicit loopback `bindcmdaddress 127.0.0.1` / `bindcmdaddress ::1`, and `maxchange 1000 1 1`; audit `/etc/chrony.d/` and `/run/chrony-dhcp/` for DHCP-injected NTP servers.
  - **DoT & DNSSEC ([roles/system/tasks/dns_over_tls.yml](../roles/system/tasks/dns_over_tls.yml)):** Assert `#<tls-servername>` pinning when `system_dot_mode == 'yes'` (warn-only in `opportunistic`, skip in `no`); audit `/etc/dnssec-trust-anchors.d/`.
  - **CA trust ([common/tasks/csb_detect.yml](../common/tasks/csb_detect.yml)):** Verify matched CSB anchors are root-owned, non-symlink, valid X.509 PEM (`openssl x509 -noout`); run `rpm -qf` warn-only on `is_rhel` only (Fedora CSB anchors are Ansible-deployed — never flip `csb_detected=false`). Audit `/etc/pki/ca-trust/source/anchors/` for unowned certs.
  - **OpenShift & Podman TLS ([roles/dotfiles/files/ci-login.py](../roles/dotfiles/files/ci-login.py), `zshrc.j2`):** Pass `--insecure-skip-tls-verify=false` to `oc login` (`ci-login.py:38`, `zshrc.j2:347`) and `--tls-verify=true` to `podman login` (`ci-login.py:59-63`); audit kubeconfigs (`0600`, reject `insecure-skip-tls-verify: true`).
- **Opt-In:**
  - `system_chrony_disable_cmdport: false`: emits `cmdport 0` paired with updating `scripts/smoke-test.sh:3255-3288` so unprivileged `506 Cannot talk to daemon` records `WARN "needs root"` instead of failing `chrony-nts-active`.
  - **`system_dns_strict: false`:**
    - Sets `DNSOverTLS=yes` + `DNSSEC=yes` in `99-dot.conf`; keeps `nm.yml`'s `dns=systemd-resolved` (§2), deploys `/etc/NetworkManager/conf.d/99-dns-strict.conf` (`not csb_detected`, registered under `sys_time_dns`) with `[connection.dns-strict]` (`match-device=type:ethernet;type:wifi`, `connection.dns-over-tls=2`, `connection.dnssec=2`), and sets `ipv4.ignore-auto-dns yes` / `ipv6.ignore-auto-dns yes` on ethernet/wifi profiles via `nmcli`.
    - In [roles/system/tasks/firewall.yml](../roles/system/tasks/firewall.yml) (`sys_remote_access`, guarded on `not csb_detected` + live `99-dot.conf` check), deploy firewalld policy `/etc/firewalld/policies/block-out-dns.xml` (<= 17 chars for firewalld 1.x / Rocky 9 compat) + `firewall-cmd --reload` (`ingress-zone: HOST`, **`egress-zone: drop`**, `target: CONTINUE`, priority `-100` accept `100.100.100.100:53`, reject IPv4/IPv6 port 53; `lo` is auto-exempt by firewalld, §2). Bind unzoned `tun+`, `wg+`, and `podman+` interfaces to a dedicated non-`drop` zone (`vpn-dns-exempt`, `target: DROP`).
    - **Reversibility:** Add matching `when: not (system_dns_strict | bool)` teardown tasks in both `sys_time_dns` (`nmcli ... ignore-auto-dns no`, delete `99-dns-strict.conf`) and `sys_remote_access` (delete `block-out-dns.xml`, `vpn-dns-exempt` + reload) plus one offline console undo block in `rollout-recovery.md`.
  - **macOS encrypted DNS (`desktop`):** Render `com.apple.dnsSettings.managed` `.mobileconfig` (Cloudflare/Quad9) to `~/Library/Application Support/laptop-setup/encrypted-dns.mobileconfig` with documented one-time interactive install in System Settings (macOS Big Sur+ disables silent CLI `profiles install`).
  - **Kerberos (`sys_optional`, new `roles/system/tasks/kerberos.yml`, `become: true`, strictly `not csb_detected`):** Opt-in `system_kerberos_hardening: false` deploying `/etc/krb5.conf.d/00-hardening.conf` (§2): `permitted_enctypes = aes256-cts-hmac-sha384-192 aes256-cts-hmac-sha1-96`, `dns_canonicalize_hostname = false`, `rdns = false`, `dns_lookup_realm = false`, `forwardable = false`, `proxiable = false`, `default_ccache_name = KEYRING:persistent:%{uid}`, `spake_preauth_groups = edwards25519` (set `dns_lookup_kdc = false` only after asserting explicit `[realms]` KDC entries exist).
  - Optional operator-local CA SHA-256 pins in gitignored `config.yml` (fail closed on mismatch rather than disabling `csb_detected`).
- **Verify:** New smoke checks `chrony-nts-aead-15`, `ca-anchors-audit`, `macos-encrypted-dns` (under `desktop.verify_macos:`, checking `/usr/bin/profiles list` + `scutil --dns`); updated `chrony-nts-active` (when `cmdport` disabled); [scripts/test-chrony-template.py](../scripts/test-chrony-template.py).

---

## 6. Phase 2 (P2) — KDFs, Hardware MFA, Disk Encryption, and Secret-at-Rest Elimination

### P2.1 (PR-2a) Password Hashing, GRUB PBKDF2, `pwquality`, and Hardware MFA

**Chunks:** `sys_signin`, `sys_optional`

- **Default:**
  - **Yescrypt & PAM ([roles/system/tasks/account_hardening.yml](../roles/system/tasks/account_hardening.yml), [roles/system/tasks/pam.yml](../roles/system/tasks/pam.yml), [roles/system/tasks/authselect_fingerprint.yml](../roles/system/tasks/authselect_fingerprint.yml)):**
    - Parameterize `system_yescrypt_cost_factor: 5` (preserves `molecule/shared/verify-dnf.yml:445-446`); run `authselect check` during provisioning; reject `nullok` in PAM stacks.
    - Fail closed (not warn) if `authselect select sssd --force` fails (`:24-45`), and update `:31` to recognize a managed custom profile (`^(sssd|ipa-client|ipa|custom/<name>)( |$)`) so reruns never wipe custom `yescrypt`/`pam_u2f` profiles.
  - **GRUB PBKDF2 bug fixes ([roles/system/tasks/grub_password.yml](../roles/system/tasks/grub_password.yml), [roles/system/handlers/main.yml](../roles/system/handlers/main.yml)):**
    - Parameterize `system_grub_pbkdf2_min_rounds: 200000` and tighten hash regex (`:89`) to `^grub\.pbkdf2\.sha512\.[0-9]+\.[0-9a-fA-F]{32,}\.[0-9a-fA-F]{128}$`.
    - Remove broken `/etc/grub.d/41_protect_entries` (`grub_password.yml:180-215` and `handlers/main.yml:248-255`) and strip legacy password lines from `/etc/grub.d/40_custom`. Use Fedora `/boot/grub2/user.cfg` (`0600`) / Debian `/etc/grub.d/01_users` (`0700`) + `GRUB_DISABLE_RECOVERY=true`, and enforce `chmod 0600` in `Regenerate GRUB configuration` (accepting `0600` or Debian `0400`, i.e., `mode & 0177 == 0`, in `grub-cfg-mode`).
  - **`pwquality` (`vars.yml:102-109`):** Keep `system_pwquality_minlen: 14` default; enforce `dictcheck = 1`, `usercheck = 1`, `enforcing = 1`.
- **Opt-In:**
  - `system_yescrypt_cost_factor`: `8` (128 MiB) or `9` (256 MiB), applied to `/etc/login.defs` (lifting `not is_apt` at `account_hardening.yml:151` when > 5) and `pam_unix.so yescrypt rounds=...` — via a custom `authselect` profile on Fedora/RHEL (`not csb_detected`), or by editing `/etc/pam.d/common-password` directly on Debian 13 (matching `pam.yml:268-276`; **never** `pam-auth-update --force`, which wipes `pam_faillock`/`pam_pwhistory`!).
  - `system_grub_pbkdf2_min_rounds: 1000000` (1,000,000+ rounds); `system_pwquality_minlen: 20`.
  - **`system_pam_u2f_enabled: false` (`not csb_detected`, warn/block on headless/SSH-managed hosts):** Install `pam-u2f` (`is_dnf`; Rocky 9 needs EPEL) / `libpam-u2f` (`is_apt`) and emit **`auth required pam_u2f.so`** `cue authfile=/etc/u2f_mappings pinverification=1` with `without-pam-u2f-nouserok` via custom `authselect` profile (never `sufficient`, never `userverification=1`). **Mandatory lockout guard:** abort unless `pam_u2f.so` exists on disk, `/etc/u2f_mappings` is root-owned `0644`, covers `real_user_id` with **>= 2 distinct key handles** (validated for origin/hostname), and USBGuard allows every backup YubiKey (never combine `usb-protection-level='always'` without explicit backup-key allow rules); verify `sudo` in a second shell and document in [docs/rollout-recovery.md](../docs/rollout-recovery.md) that `rd.break` requires the GRUB password (fallback: live USB + LUKS2 passphrase + `chroot`).
- **Verify:** New smoke check `grub-cfg-mode`; updated `yescrypt-cost` (`scripts/smoke-test.sh:3400`) and `authselect-check`; `molecule/fedora`, `molecule/debian`.

### P2.2 (PR-2b) Full-Disk Encryption Audits (LUKS2 + macOS FileVault)

**Chunks:** `sys_mounts` / `scripts/smoke-test.sh`, `desktop` (macOS `verify_macos:`)

- **Default:**
  - **Linux LUKS2 (`luks-crypto-params`):** Inspect `cryptsetup luksDump` when root: require LUKS2 (fail LUKS1), XTS key size >= 512 bits (AES-256), `argon2id` PBKDF, 4K sector info, and zero unencrypted disk swap. *(Platform RoT / AMD TSME / Intel TME / Boot Guard audit lives in PR-4b `fwupd-hsi`.)*
  - **Documentation ([SECURITY.md](../SECURITY.md)):** Document online Argon2id tuning (owner only, at the console, after `cryptsetup luksHeaderBackup`: `cryptsetup luksConvertKey --pbkdf argon2id --pbkdf-memory 2097152 --pbkdf-parallel 4 --iter-time 5000 <dev>` — 2 GiB in KiB; 4 GiB only on >= 16 GiB RAM hosts) and GRUB2 TPM2 binding requiring **`--tpm2-with-pin=yes --tpm2-pcrs=7+14`** (or `0+7+14`) + GRUB password (never PIN-less TPM2 on GRUB2, which allows `rd.break` bypass; §2).
  - **macOS audits (under `desktop.verify_macos:`, `PASS "not applicable"` on Linux):** Add `macos-filevault` (`fdesetup status`), `macos-sip` (`csrutil status`), `macos-gatekeeper` (`spctl --status`), and `macos-keychain-lock`.
- **Opt-In:** None (read-only audits + docs; LUKS2 reformat options in P5.2).
- **Verify:** New smoke checks `luks-crypto-params`, `macos-filevault`, `macos-sip`, `macos-gatekeeper`, `macos-keychain-lock`; updated `luks-encryption`.

### P2.3 (PR-2c) Plaintext Credential, Memory, Vault-Script, and Clipboard Hardening

**Chunks:** `drive_sync`, `agents`, `containers`, `dotfiles`, `desktop`, `scripts/`

- **Default:**
  - **Token HMAC ([roles/claude/tasks/acli.yml](../roles/claude/tasks/acli.yml) `:106-107`):** Replace unsalted `sha256(acli_api_token)` with keyed HMAC-SHA-512 using a per-machine random key (`0600`).
  - **Process dump hardening:** Add `prctl(PR_SET_DUMPABLE, 0)` in [scripts/pw-migrate.py](../scripts/pw-migrate.py) (already sets `RLIMIT_CORE=(0, 0)` at `:255`), and set both `PR_SET_DUMPABLE=0` and `RLIMIT_CORE=(0, 0)` in `scripts/vault-set-*.py`, [scripts/vault-merge.py](../scripts/vault-merge.py), and `scripts/chrome-bookmarks-curated.py`. In `pw-migrate.py:167-176`, fail closed on unencrypted disk swap, reject untrusted `BW_CMD`, and require a `0700` private parent dir (never `/dev/shm` `1777`).
  - **Vault script hardening:**
    - Isolate `git` subprocesses directly inside `vault-init.sh`, `setup-yubikeys.sh`, `backup.sh`, `vault-set-*.py`, and `vault-merge.py` via `env -u GIT_CONFIG_PARAMETERS -u GIT_CONFIG_COUNT -u GIT_EXEC_PATH -u GIT_SSH_COMMAND GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1` (keeps the 6 test suites setting `GIT_CONFIG_GLOBAL=/dev/null` green).
    - Sanitize `PATH` before `ykman` in [scripts/write-vault-pass.sh](../scripts/write-vault-pass.sh) (`:33,36`); verify `scripts/vault-pass.sh.sha256` in [scripts/vault-set-signing-key.py](../scripts/vault-set-signing-key.py) (`:136`); add `-o StrictHostKeyChecking=yes -o BatchMode=yes -o IdentitiesOnly=yes` in [scripts/vault-import.sh](../scripts/vault-import.sh) (`:93`); enforce `0600` + `O_NOFOLLOW` in [scripts/vault-set-drive-token.py](../scripts/vault-set-drive-token.py) (`:34-39`).
  - **Shared vault fixes ([scripts/vault-shared.sh](../scripts/vault-shared.sh)):**
    - Replace predictable `$SIGNERS.tmp.$$` (`:242`) with `mktemp`; maintain `$CONF/vault-revoked-signers` (`0600`, non-symlink — copying `~/.config/git/revoked_signers` when `~/.config/git/allowed_signers` exists and failing closed if missing, or materializing an empty `0600` file during pre-`dotfiles` `vault-join` / pre-PR-3a), include it in the `VERIFIED` cache key (`:244`), assert `[[ -f $REVOKED && ! -L $REVOKED ]]` (§2), and pass `-c gpg.ssh.revocationFile=...` (`:257`).
    - Harden `fetch`/`merge` (`:158,165`) with `-c core.fsmonitor=false -c core.hooksPath=/dev/null -c filter.lfs.smudge= -c filter.lfs.process=`; pin `gpg.ssh.program`; use full 256-bit hash for `VERIFIED`.
    - **Offline-safe staleness:** Never gate `vault-pass.sh` or `vault-view` on `FETCH_HEAD` age (warn only, preserving offline read recovery); fail closed immediately on `fetch` error for mutating commands (`edit`/`add-key`/`remove-key`/`*-token`/`*-key`); handle missing `.git/FETCH_HEAD` and provide `OFFLINE=1` override on `vault-pull`.
  - **Desktop clipboard, lock & shell history:**
    - On Sway ([roles/desktop/templates/sway.config.j2](../roles/desktop/templates/sway.config.j2)), pair `cliphist wipe` with `wl-copy -c` on `timeout`, `before-sleep`, `lock`, and `$mod+Ctrl+l`.
    - On i3 ([roles/desktop/templates/i3.config.j2](../roles/desktop/templates/i3.config.j2)), deploy `~/.config/clipit/clipitrc` (`save_history=0`) and route `xss-lock`, `xautolock -locker`, and `$mod+Ctrl+l` through a lock wrapper (`~/.local/bin/i3-lock`) that clears X11 clipboard/primary (`xclip`), removes any legacy `~/.local/share/clipit/history`, restarts `clipit -n` (flushing in-memory history), and execs `i3lock --nofork -e --show-failed-attempts`.
    - Add secret-command `HISTORY_IGNORE`/`HISTIGNORE` patterns in `zshrc.j2`/`bashrc.j2`.
- **Opt-In:**
  - **`drive_sync_crypt_enabled: false` ([roles/drive_sync/tasks/main.yml](../roles/drive_sync/tasks/main.yml), [roles/drive_sync/templates/drive-sync.sh.j2](../roles/drive_sync/templates/drive-sync.sh.j2)):**
    - Keep `rclone.conf` as `0600` INI containing `[drive-<account>]` + `[drive-crypt-<account>]` pointing at a distinct `laptop-drive-crypt` path (`type = crypt`, `XSalsa20-Poly1305` 256-bit, **no** `password`/`password2` on disk — preserves `ini_file`, `awk` `has_token()`, and `rc about "drive-$account:"`).
    - Store >= 256-bit random `password`/`password2` in the shared Ansible vault (`vault_drive_crypt_passwords.<account>`, protected by >= 2 YubiKeys — prevents machine-loss SPOF and enables cross-machine `pull`/`adopt`; never human passphrases due to `scrypt` `N=16384`; `filename_encryption = standard` uses deterministic AES-256-EME). Seed local `systemd-creds encrypt --user --with-key=host+tpm2` (without fragile PCR lock) / macOS Keychain during `make apply CHUNK=drive_sync`, and have `drive-sync` unwrap (`systemd-creds decrypt --user` / `security`) + `rclone obscure` into `RCLONE_CRYPT_PASSWORD`/`RCLONE_CRYPT_PASSWORD2` at runtime (reserve touch-gated YubiKey `age` strictly for manual-only mode with timer disabled).
  - `codex_credentials_store: file` ([roles/codex/tasks/main.yml](../roles/codex/tasks/main.yml); set `keyring` on macOS/GNOME GUI hosts, updating `logins.py` and `codex-work-login` in `smoke-test.sh`); `containers_credential_helper: ""` ([roles/containers/tasks/main.yml](../roles/containers/tasks/main.yml); `secretservice`/`osxkeychain`).
  - Hardware-only vault signers (`sk-ssh-ed25519@openssh.com` in `vault-shared.sh:196`); Sway removal of `inhibit_idle fullscreen`; OSC 52 write disable in `alacritty.toml.j2`/`ghostty.config.j2`.
- **Verify:** Updated smoke check `codex-work-login` (when `keyring` enabled); [scripts/test-pw-migrate.py](../scripts/test-pw-migrate.py), `scripts/test-vault-shared.py`, [scripts/test-vault-import.py](../scripts/test-vault-import.py), `scripts/test-drive-sync.py`.

---

## 7. Phase 3 (P3) — Supply Chain, Repo Signing, Tooling, Containers, and Agent Integrity

### P3.1 (PR-3a) Re-Enable `.gpg-enforcement` and Harden CI/Hooks

**Chunks:** `.gpg-enforcement`, `.githooks/`, `.github/workflows/`, `dotfiles`, `scripts/`; *prereq: owner hardware key rotation (Decision #4)*

- **Default:**
  - **Flip `.gpg-enforcement` -> `enabled`:**
    - Add `gnupg` to `Makefile:234,236` (macOS/Debian bootstrap). Replace placeholder `collections-dist/signing-key.asc` and `SHA256SUMS.asc` with hardware-backed owner signing key (requiring **>= 2 hardware signing keys**, Decision #4); remove `SKIP_GPG_VERIFY: "1"` from [.github/workflows/linting.yml](../.github/workflows/linting.yml) (`:54,394`) and add `unexport SKIP_GPG_VERIFY` to `Makefile`.
    - In [scripts/verify-collections.sh](../scripts/verify-collections.sh) (`:58-60`), verify `SHA256SUMS.asc` via an isolated temp `GNUPGHOME`/`gpgv` keyring imported from `collections-dist/signing-key.asc` **after asserting its primary fingerprint matches a hardcoded constant in `verify-collections.sh`** (works on empty fresh-machine `~/.gnupg` and CI without `SKIP_GPG_VERIFY`); add `--no-same-owner --no-same-permissions` + pre-extraction member validation to `tar -xzf` (`:135`).
    - Extend `PYTHON_MANIFEST.json` ([scripts/gen-collection-manifest.py](../scripts/gen-collection-manifest.py)) to hash all collection files (`meta/runtime.yml`, YAML, Jinja, `.py`, `.so`).
  - **Vendor verification:** Enforce `curl --proto '=https' --tlsv1.3` in [scripts/verify-collections-galaxy.sh](../scripts/verify-collections-galaxy.sh) (`:52`) and pin upstream collection commit SHAs (not mutable tags) in [scripts/verify-vendor-tarball.sh](../scripts/verify-vendor-tarball.sh) (`:78-80`).
  - **Git signing revocation ([roles/dotfiles/templates/gitconfig.j2](../roles/dotfiles/templates/gitconfig.j2)):** Add `gpg.ssh.revocationFile = ~/.config/git/revoked_signers` and deploy `~/.config/git/revoked_signers` (`0600`, even empty) **unconditionally** (outside `roles/dotfiles/tasks/main.yml:273`'s `ssh_signing_key_pub` guard — prevents Git fail-open on fresh machines, §2; update `test-rendered-configs.py` temp `HOME`s).
  - **CI & hook hardening (all 6 `.github/workflows/`):**
    - Verify **all** `.sha256` baselines in `linting.yml:377-390` and add baselines for `parse-config.py`, `verify-vendor-tarball.sh`, `bootstrap-hooks.py`, `gpg-policy.sh`, `pre-push`, and `commit-msg`.
    - Read `allowedSignersFile` from `BASE_SHA` (`git show "$BASE_SHA:..."`) or an immutable workflow constant (never PR `HEAD`) in `.githooks/pre-push` and `linting.yml` (`git -c gpg.ssh.allowedSignersFile=... -c gpg.openpgp.program=false -c gpg.x509.program=false verify-commit`, covering `workflow_dispatch` and new branches).
    - Expand `critical_pattern` across `commit-msg`, `pre-push`, and `linting.yml` to cover `roles/`, `common/`, `group_vars/`, `site.yml`, `ansible.cfg`, and all lockfiles, paired with GitHub Rulesets on `main`.
    - Validate **all three** committed npm lockfiles (`package-lock.json`, `roles/codex/files/package-lock.json`, `roles/claude/files/browser-cli/package-lock.json`) in `linting.yml:670-689` and fail on missing/empty `integrity`.
    - Sanitize `DYLD_*`, `OPENSSL_CONF`, `ANSIBLE_*_PLUGINS`, `PYTHONUSERSITE` in CI; download `lychee`/`actionlint`/`zizmor` into `${RUNNER_TEMP}`; assert `head_repository.full_name == github.repository` in `macos-runner-retry.yml`; stop exporting `GH_TOKEN` to the entire `molecule test` tree; add StepSecurity `harden-runner` egress allowlisting.
- **Opt-In:** None.
- **Verify:** [scripts/test-workflow-guards.py](../scripts/test-workflow-guards.py), `scripts/test-hook-baselines.py`, [scripts/test-collection-source-verifier.py](../scripts/test-collection-source-verifier.py), `make gate`.

### P3.2 (PR-3b) Binaries, Package Managers, RPM/Flatpak, and GnuPG Defaults

**Chunks:** `packages`, `distrobox`, `repos_dnf`, `sys_time_dns`, `dotfiles`, `scripts/`

- **Default:**
  - **Multi-root binary verification (`roles/packages/`, [scripts/bootstrap-hooks.py](../scripts/bootstrap-hooks.py)):**
    - Pair SHA-512 pins with each upstream's actual published signature (plus pinned Sigstore TUF root):
      - **Cosign / GitHub Attestation:** Install `cosign` **before** `kubectl`/`sops` (verifying first install offline via `openssl dgst` vs. committed pinned `release-cosign.pub`, zero `gh auth` needed; include on `personal` if `sops` Option B is chosen). Verify `kubectl` (`.sig` + `.cert`), `sops` (`.checksums.sigstore.json`), and `zizmor` (`cosign verify-blob`, or `gh attestation verify` gated on `gh auth status` falling back to pinned SHA-512 before `docs/first-provision.md` step 6).
      - **GPG:** `helm` (`.tar.gz.asc` from GitHub Releases — `get.helm.sh` returns 404), `oc`/`opm` (`sha256sum.txt.gpg` inline OpenPGP vs. Red Hat Product Security key), `oras` (`.asc`), Linux `acli` (`repomd.xml.asc` -> `primary.xml` -> RPM hash; no upstream macOS sig). *(Upstream `gitleaks` publishes zero sigs/attestations: keep SHA-512 pin or build from pinned Go module/`go.sum`.)*
    - Apply `CGO_ENABLED=0` only to pure-Go tools (keep `CGO_ENABLED=1` for `subctl` and `golangci-lint`). Remove redundant unverified `kubectl-krew update` ([roles/packages/tasks/main.yml](../roles/packages/tasks/main.yml) `:591-598`). Harden `bootstrap-hooks.py` (TLS 1.3, `--bin-dir` symlink check, sync `gitleaks` pin in `check-vars-sync.py`).
    - **Hash-pinned Python CLI tools (replacing unpinned [roles/packages/tasks/install_pipx.yml](../roles/packages/tasks/install_pipx.yml)):** `pipx`/`community.general.pipx` cannot run `pip --require-hashes` with a positional package name; install `yamllint` and `ansible-lint` into dedicated Ansible-managed venvs (`python3 -m venv` + `pip install --require-hashes -r roles/packages/files/{yamllint,ansible-lint}.lock`) and symlink into `~/.local/bin/` (or pre-download hash-verified wheels offline with `--no-index --find-links`).
  - **macOS builds & Homebrew:** In [roles/packages/tasks/install_macos_source_build.yml](../roles/packages/tasks/install_macos_source_build.yml) (`:72-85`), clear `CC`, `CXX`, `MAKEFLAGS`, `CPATH`, `LIBRARY_PATH`, `SDKROOT`, `DYLD_*` and add `--options runtime` to `codesign`. Verify `codesign --verify --deep --strict` + `spctl --assess` on `AeroSpace.app` before clearing `com.apple.quarantine` (`install_brew.yml:269-279`).
  - **npm, Flatpak & updater sandboxing:**
    - Clear `NPM_CONFIG_USERCONFIG`/`NPM_CONFIG_GLOBALCONFIG` during `codex`/`playwright-cli` installs. Run `npm audit signatures` on local `npm ci` (`browser.yml`, CI `linting.yml`); for global `codex` (`npm audit signatures --global` returns `EAUDITGLOBAL`), stage local `npm ci --ignore-scripts` + `npm audit signatures` in a temp dir (or `get_url` + SRI/SHA-512 tarballs) and install offline into `codex_npm_prefix`.
    - In [roles/system/tasks/dnf_automatic.yml](../roles/system/tasks/dnf_automatic.yml) (`:119-146`), assert Flatpak remotes enforce `gpg-verify=true` and `gpg-verify-summary=true` (no `no-gpg-verify` in `flatpak remotes --columns=name,options`).
    - Apply safe systemd directives (`UMask=0077`, `LockPersonality=yes`, `RestrictRealtime=yes`) to `laptop-user-update.service.j2` and `flatpak-update.service`, explicitly **excluding** `NoNewPrivileges=yes`/`RestrictNamespaces=yes`/`ProtectHome=yes` where `podman`/`distrobox`/`flatpak`/`bwrap` run.
  - **DNF / RPM keys ([roles/repos_dnf/files/import-pinned-key.sh](../roles/repos_dnf/files/import-pinned-key.sh), [roles/repos_dnf/tasks/main.yml](../roles/repos_dnf/tasks/main.yml)):**
    - Guard `/etc/dnf/dnf.conf` globals (`gpgcheck=1`, `localpkg_gpgcheck=1`, `sslverify=1`, `countme=False`) on `not csb_rhel`; set `sslverify: true` on every `yum_repository`; audit `rpm -qa gpg-pubkey` and `/etc/yum.repos.d/` (warn-only on `csb_detected`).
    - In `import-pinned-key.sh`, extract full fingerprints via `rpm -q gpg-pubkey --qf '%{DESCRIPTION}\n' | gpg --batch --homedir "$home" --show-keys --with-colons` (preserves EL9/EL10 RPM 4.x with zero 32-bit collisions); hard-reject revoked keys and DSA; accept multi-key vendor files if >= 1 non-expired pinned primary key exists (`gh-cli` ships a retired expired key alongside its active key); warn-only via legacy allowlist for `gcloud-el9` (RSA-2048 + SHA-1 self-sig); enforce `curl --proto '=https' --proto-redir '=https' --tlsv1.3 --connect-timeout 15 --max-time 60 --max-filesize 1048576`; accept 64-hex OpenPGP v6 fingerprints.
    - Fix `google-cloud-cli` first-install TOCTOU (`dnf repoquery` before install; `repos_dnf_gcloud_min_version` tracked-only).
    - Replace `rpmfusion-*-release` RPMs with pinned `yum_repository` + `includepkgs`; check `repo_gpgcheck`/`sslverify`/`baseurl` in existing-repo pre-checks.
  - **GnuPG defaults (`roles/dotfiles/templates/gpg.conf.j2`):** Deploy `~/.gnupg/gpg.conf` with `personal-cipher-preferences AES256`, `personal-digest-preferences SHA512 SHA384`, `cert-digest-algo SHA512`, `s2k-cipher-algo AES256`, `s2k-digest-algo SHA512`, `s2k-mode 3`, `s2k-count 65011712`, `disable-cipher-algo 3DES`, `weak-digest SHA1`, `require-cross-certification`, `no-emit-version`.
- **Opt-In:** `packages_gotoolchain: auto` (opt-in `local` for Go >= 1.26 hosts, synced across `defaults/main.yml:323`, `zshenv.j2:27`, `container-provision.yml:150,219`); `packages_brew_verify_attestations: false` (`HOMEBREW_VERIFY_ATTESTATIONS=1` after `gh` install); signature/cooldown gating in [roles/packages/files/laptop-user-update.sh](../roles/packages/files/laptop-user-update.sh); `~/.curlrc` TLS 1.3-only (P5.3).
- **Verify:** New smoke check `rpm-keyring-audit`; [scripts/test-repos-dnf.py](../scripts/test-repos-dnf.py), [scripts/test-bootstrap-hooks.py](../scripts/test-bootstrap-hooks.py), [scripts/test-auto-updates.py](../scripts/test-auto-updates.py).

### P3.3 (PR-3c) Containers and Virtualization

**Chunks:** `containers`, `distrobox`, `packages`, `sys_remote_access`

- **Default:**
  - **Containers ([roles/containers/templates/policy.json.j2](../roles/containers/templates/policy.json.j2), [roles/containers/tasks/macos.yml](../roles/containers/tasks/macos.yml)):**
    - Explicitly set `"signedIdentity": {"type": "matchRepoDigestOrExact"}` on `signedBy` and `sigstoreSigned` rules (do **not** use `matchRepository`, which downgrades tagged pulls!).
    - In `macos.yml`, deploy `/etc/containers/policy.json`, `/etc/containers/registries.conf.d/99-short-name-mode.conf`, and (when `registry.redhat.io` is enabled) the pinned Red Hat container release GPG key to `/etc/pki/rpm-gpg/RPM-GPG-KEY-redhat-release` inside the Podman VM via `podman machine ssh` (passing a VM-specific `_containers_policy_rh_gpg_enabled` flag to `policy.json.j2`, since `is_dnf` is `false` on macOS!), and run `sudo chmod 0600 /root/.config/containers/auth.json`; audit for `insecure = true` registries.
    - Tighten distrobox image digest assert to `@sha256:[0-9a-f]{64}$` and remove or gate `/tmp/oc_rescue_fired` (updating `molecule/container-offline/{prepare,verify}.yml` and `molecule/container-offline-distrobox/{prepare,verify}.yml`).
  - **Virtualization ([roles/packages/tasks/install_virtualization.yml](../roles/packages/tasks/install_virtualization.yml), `firewall.yml`):**
    - Install `swtpm`, `swtpm-tools`, `edk2-ovmf` (within the existing CSB rescue flow; all present in Fedora and RHEL/Rocky 9 AppStream).
    - Harden `/etc/libvirt/qemu.conf` (`become: true`, `tags: [become]`, guarded on `not csb_rhel`, `not system_is_container`, `_packages_virt_install is succeeded`, notifying/restarting `virtqemud.service` when active) with safe localhost defaults: `security_driver = "selinux"`, `seccomp_sandbox = 1`, `namespaces = ["mount"]`, `vnc_listen = "127.0.0.1"`, `spice_listen = "127.0.0.1"`.
    - Drop the `ssh_port | int != 22` gate when removing `ssh` from the `libvirt` firewalld zone **while retaining `system_firewall_manage_zone | bool` (`not csb_rhel`)** (`install_virtualization.yml:102`, `firewall.yml:300`; update `test-rollout.py:105`).
- **Opt-In:**
  - Repo-scoped `sigstoreSigned` rules in `policy.json.j2` (pinned Fulcio/Rekor/OIDC identities + `matchRepoDigestOrExact` + `/etc/containers/registries.d/*.yaml` `use-sigstore-attachments: true`; never blanket on `ghcr.io`).
  - `containers_enforce_fqin_override: false` (`short-name-mode = "enforcing"` when enabled); `containers_macos_machine_image: ""` (optional/opt-in CoreOS image digest, or keyed by `podman` minor version so Homebrew bumps do not break fresh Macs).
  - `packages_libvirt_add_user_group: true` (preserves `make bootstrap-test` at `Makefile:288-305` and `make test-vm`/`guard-libvirt-group` at `Makefile:711-714`; set `false` for AI-agent isolation).
  - `packages_libvirt_console_tls: false` (`vnc_tls = 1`, `spice_tls = 1`, `default_tls_x509_verify = 1` paired with X.509 CA + server certs in `/etc/pki/libvirt-{vnc,spice}/`).
- **Verify:** [scripts/test-podman-distrobox.py](../scripts/test-podman-distrobox.py), [scripts/test-rollout.py](../scripts/test-rollout.py), `molecule/container-offline`, `molecule/distrobox-role`.

### P3.4 (PR-3d) Agent Supply Chain and Orchestration Integrity

**Chunks:** `agents`, `dotfiles`, `desktop`

- **Default:**
  - **Sync & plugin hardening:**
    - In [roles/common/files/agent-config-sync.sh](../roles/common/files/agent-config-sync.sh) and [roles/common/tasks/agent_config_sync.yml](../roles/common/tasks/agent_config_sync.yml), persist last-seen commit SHA **keyed by `(url, branch)`** (so branch/URL changes don't deadlock sync) and enforce `git merge-base --is-ancestor "$last" "$head"` (closes `+refs/heads/` rollback), reject `file:///` outside test mode, and replace SHA-1 `git hash-object` with portable `python3 -I` SHA-512 normalizing trailing newlines identically (`sys.stdin.buffer.read().rstrip(b'\n')`).
    - Disable `autoUpdate: true` on `claude-skills` in [roles/claude/defaults/main.yml](../roles/claude/defaults/main.yml) (`:100-118`, syncing via verified local clone). Pin third-party work plugin marketplaces (`ai-helpers`, `shipyard`, `submariner-release-management`) by cloning via `ansible.builtin.git` (`version: <40-hex-sha>`) into a managed local cache directory and referencing `{"source": "directory", "path": "..."}` with `autoUpdate: false` (Claude's `extraKnownMarketplaces` `github`/`git` schema has `additionalProperties: false` and no `sha` field).
  - **User systemd guards:**
    - Keep `when: is_linux and not system_is_container` on `roles/claude/tasks/main.yml:692-710` (removing only the `claude_queue_enabled` gate — warn-only when `claude_queue_enabled: false` + `claude_systemd_user_unit_allowlist_extra: []`), and include `logins.{service,timer}`, `laptop-agent-config-sync.{service,timer}`, and `agent-tmp-clean.{service,timer}`.
    - Extend drop-in scans ([roles/claude/tasks/agent_getty.yml](../roles/claude/tasks/agent_getty.yml) `:81-93`) to `claude-queue`, `laptop-agent-config-sync`, `laptop-user-update`, `ssh-agent`, and `drive-sync-push`.
    - Add safe directives (`UMask=0077`, `LockPersonality=yes`, `RestrictRealtime=yes` — no `NoNewPrivileges`/`RestrictNamespaces`/`ProtectHome` on agent/podman units) to `agent-getty@.service.j2`, `agent-manager-upkeep.service.j2`, `agent-start-reap.service.j2`, and `logins.service.j2`.
  - **Logins & helper fixes:**
    - Allowlist-validate `logins_list_extra` in [roles/dotfiles/tasks/logins.yml](../roles/dotfiles/tasks/logins.yml) (`:17-43`) and `parse-config.py`; eliminate raw `zsh -c` ([roles/dotfiles/files/logins.py](../roles/dotfiles/files/logins.py) `:646`) and arbitrary `argv` from user-writable `logins.json`.
    - Remove `eval` (`:240`) and predictable `$file.$$` (`:86`) from [roles/desktop/templates/sketchybar-status.sh.j2](../roles/desktop/templates/sketchybar-status.sh.j2); fix predictable `.tmp` in [roles/claude/files/claude-project-modes.py](../roles/claude/files/claude-project-modes.py) (`:120-123`); hash `playwright-cli` JS files in [roles/claude/templates/playwright-cli-wrapper.js.j2](../roles/claude/templates/playwright-cli-wrapper.js.j2).
- **Opt-In:**
  - `agent_config_sync_verify_commit: false` (requires `git verify-commit` against root-owned `/etc/laptop-setup/allowed_signers` when deployed by Play 1, falling back to `~/.config/git/allowed_signers` with `gpg.openpgp.program=false`, `gpg.x509.program=false`; opt-in until PR-3a flips `.gpg-enforcement` and `agents` resolves `allowed_signers` independently of `dotfiles`).
  - Signed queue envelopes in [roles/claude/files/claude-queue-poller.sh](../roles/claude/files/claude-queue-poller.sh) binding `(namespace="claude-queue", queue_repo, issue_number, target_repo, expires_utc, nonce)` against a persisted processed-nonce log.
  - `claude_cross_session_inbound: hold` (or `refuse`, mitigating cross-session steering) and `claude_project_mode_override: false`.
- **Verify:** [scripts/test-agent-config-sync.py](../scripts/test-agent-config-sync.py), [scripts/test-agent-getty.py](../scripts/test-agent-getty.py), [scripts/test-logins.py](../scripts/test-logins.py), [scripts/test-claude-project-modes.py](../scripts/test-claude-project-modes.py), `make test-poller`.

---

## 8. Phase 4 (P4) — OS, Audit/FSS, Hardware Bus, Browsers, and Cross-Platform Parity

### P4.1 (PR-4a) `journald` Forward Secure Sealing (FSS), `auditd`, and AIDE

**Chunks:** `sys_baseline`, `sys_auditd`, `sys_lockdown`, `sys_optional`, `sys_time_dns`

- **Default:**
  - **`journald` ([roles/system/templates/journald-99-hardening.conf.j2](../roles/system/templates/journald-99-hardening.conf.j2)):** Pin `Seal=yes` (§2), `Audit=yes`, `SplitMode=uid`, `ForwardToWall=no`, and allowlist-validate `system_journald_storage`.
  - **`auditd` ([roles/system/templates/auditd-system.rules.j2](../roles/system/templates/auditd-system.rules.j2), [roles/system/tasks/auditd.yml](../roles/system/tasks/auditd.yml), [roles/system/files/audit-policy.py](../roles/system/files/audit-policy.py)):**
    - Raise ring buffer (`max_log_file: 32`, `num_logs: 10`; update `auditd.yml:196` and `molecule/shared/verify-common.yml:1666-1683`).
    - Add low-noise modern syscalls: `fsopen`, `fsmount`, `move_mount`, `open_tree`, `mount_setattr`, `ptrace`, `process_vm_readv`, `process_vm_writev`, `kexec_load`, `io_uring_setup`, `keyctl`, `add_key`, `request_key`, `setns`, `unshare`, plus `kexec_file_load` on **`arch=b64` only** (absent on `i386`) and `ausyscall`-probed `fchmodat2` (kernel >= 6.6; safe on RHEL/Rocky 9). *(Exclude high-volume `clone3`, `memfd_create`, and unfiltered `execveat`.)*
    - Add literal watches (no globs, no unexpanded `~`): `/etc/fstab`, `/usr/local/libexec/` on all Linux; `/etc/pki/ca-trust/`, `/etc/pki/rpm-gpg/`, `/etc/yum.repos.d/`, `/etc/dnf/` gated on `is_dnf` (prevents bogus RPM dirs on Debian); extend `audit-policy.py` with optional-watch omission running **before** `prepare_watch_directories()` (tracking `omitted_watches` in `/etc/audit/claude-code-policy.json`) for `/etc/krb5.conf`, `/etc/krb5.conf.d/`, `/etc/fwupd/`, `/var/lib/boltd/`, `{{ real_user_home }}/.codex/`, and `{{ real_user_home }}/.gemini/`.
    - Extend late-sorting rule guard (`auditd.yml:101-118`) to also reject `-D`, `-f 0`, and broad `-a never,exit`.
  - **AIDE (`sys_optional`, `sys_time_dns`):** Probe `aide --version` >= 0.19 before adding dual-family `sha512+sha3_512` to `/etc/aide.conf` `NORMAL` (RHEL/Rocky 9 ship AIDE 0.16; feed edit into `_aide_conf_changed`).
- **Opt-In:**
  - `make journald-fss-init` (runs `journalctl --setup-keys` at console, saving verification key off-host/vault — never in Ansible logs) + optional mTLS `systemd-journal-upload` and `audisp-remote` TLS shipping.
  - `system_kernel_audit_boot: false` ([roles/system/tasks/kernel_lockdown.yml](../roles/system/tasks/kernel_lockdown.yml), `sys_lockdown`): emits `audit=1 audit_backlog_limit=8192` **only** when enabled AND `systemctl is-enabled auditd` succeeds.
  - `system_aide_auto_rebaseline: true` (`dnf_automatic.yml:81`, `aide-rebaseline.service`; recommend `false` when auto-updates are off).
- **Verify:** New smoke check `journald-fss` (`PASS "not applicable"` unless enabled); [scripts/test-audit-policy.py](../scripts/test-audit-policy.py), [scripts/test-kernel-cmdline.py](../scripts/test-kernel-cmdline.py).

### P4.2 (PR-4b) Kernel Sysctls, Coredumps, Mounts, Modprobe, Firmware, USBGuard, GNOME, Wi-Fi, and Debian Parity

**Chunks:** `sys_baseline`, `sys_sysctl`, `sys_mounts`, `sys_lockdown`, `sys_usbguard`, `sys_remote_access`, `sys_signin`

- **Default:**
  - **`sysctl` ([roles/system/tasks/sysctl.yml](../roles/system/tasks/sysctl.yml)):**
    - Keep `/etc/sysctl.d/90-hardening.conf` (preserves smoke/Molecule/recovery references) + pre-plant audit rejecting unowned `91-*`..`99-*` drop-ins (allowing distro `99-sysctl.conf`, warn-only on `csb_detected`) + live `/proc/sys/` checks.
    - Pin safe defaults: `vm.mmap_min_addr: 65536`, `vm.unprivileged_userfaultfd: 0`, `dev.tty.ldisc_autoload: 0`, `arp_ignore: 1`, `arp_announce: 2`, plus `x86_64`/probe-gated `vm.mmap_rnd_bits: 32` and `vm.mmap_rnd_compat_bits: 16`. Cap `kernel.perf_event_paranoid` at `2` on Fedora/RHEL (probe for `3` on Debian/Ubuntu only).
  - **`coredumps` ([roles/system/tasks/coredumps.yml](../roles/system/tasks/coredumps.yml)):** Keep `/etc/systemd/coredump.conf.d/coredump.conf` + pre-plant audit rejecting later-sorting drop-ins (warn-only on `csb_detected`). When `system_coredump_storage == 'none'`, set `ProcessSizeMax=0`, `ExternalSizeMax=0`, `JournalSizeMax=0`, deploy `DefaultLimitCORE=0` in `/etc/systemd/{system,user}.conf.d/99-coredump.conf` (`not csb_rhel`; remove when storage != `none`), purge `/var/lib/systemd/coredump/*`, and validate `system_coredump_storage`.
  - **`mounts`, `modprobe` & `services`:** Add `fmask=0077,dmask=0077` to `/boot/efi` in `/etc/fstab` only when `umask=0077` is not already set (normalizing looser `umask=00XX`, never live VFAT `remount`); harden fstab regexes; blacklist unused in-kernel protocols/FSes (`ksmbd`, `appletalk`, `can`, `atm`, `ax25`, `netrom`, `rose`, `x25`, `phonet`, `gfs2`, `ocfs2`) in [roles/system/templates/modprobe-hardening.conf.j2](../roles/system/templates/modprobe-hardening.conf.j2); mask `debug-shell.service` in [roles/system/tasks/service_masking.yml](../roles/system/tasks/service_masking.yml).
  - **`firmware`, `bolt`, `polkit`:** In `firmware.yml` (`[fwupd]` section), version-probe `fwupdmgr --version` for 2.1.9 keys and enforce `OnlyTrusted=true`, existing `UriSchemes=https` (`:117`; opt-in `file;https` only if local signed `.cab` installs are needed), `P2pPolicy=nothing`, `TestDevices=false`; check `/usr/share/fwupd/remotes.d/lvfs.conf` vs `/etc/fwupd/remotes.d/` on Debian; audit `/etc/fwupd/remotes.d/` & `/etc/pki/fwupd*`. In `bolt.yml`, assert Thunderbolt SL2 (`secure`) or `dponly`/`iommu` (warn on SL0) and audit `/var/lib/boltd/`. Scan `/etc/polkit-1/localauthority/` for planted `.pkla` rules.
  - **`usbguard` ([roles/system/tasks/usbguard.yml](../roles/system/tasks/usbguard.yml)):** Validate `system_usbguard_extra_rules` via `usbguard-rule-parser` (`not _system_usbguard_pending and not system_is_container`); drop `E0:01:01` when Bluetooth is disabled; **fix root-equivalent IPC bypass** by ensuring `/etc/usbguard/IPCAccessControl.d/` (`0700`, `root:root`) exists before restarting `usbguard`, setting `IPCAllowedUsers=root`, `IPCAllowedGroups=` (empty), and `IPCAccessControlFiles=/etc/usbguard/IPCAccessControl.d/` in `usbguard-daemon.conf`, and granting read-only `Devices=list` via `/etc/usbguard/IPCAccessControl.d/:wheel` (`0600`, `root:root`; update `molecule/shared/verify-smoke.yml:72-73` and `smoke-test.sh:2803`).
  - **`dconf` & GDM:** Update [roles/system/tasks/main.yml](../roles/system/tasks/main.yml) (`:429`) to match `'gdm.service' in ... or 'gdm3.service' in ...` so Debian executes `dconf.yml`. Guarded on `not csb_detected`, lock `show-in-lock-screen=false`, gate `usb-protection=true` (`lockscreen` default) on `system_install_usbguard | bool`, disable GNOME RDP/VNC, and enforce GDM `AutomaticLoginEnable=false`, `TimedLoginEnable=false` (`{{ '/etc/gdm3/daemon.conf' if is_apt else '/etc/gdm/custom.conf' }}`).
  - **NetworkManager Wi-Fi ([roles/system/tasks/nm.yml](../roles/system/tasks/nm.yml)):** Guarded on `not csb_detected and not system_is_container`, deploy `[device]` `wifi.scan-rand-mac-address=yes` and `[connection.wifi-hardening]` `match-device=type:wifi`, `wifi.cloned-mac-address=stable`, `wifi-sec.pmf=2` (§2).
  - **Debian kernel parity (`is_apt`):** Add `/etc/default/grub.d/99-hardening.cfg` in `kernel_lockdown.yml` (guarded on `stat /usr/sbin/update-grub and not system_is_container`), notifying the `Regenerate GRUB configuration` handler (so `0600` on `grub.cfg` is preserved).
- **Opt-In:**
  - Stricter sysctls (`unprivileged_bpf_disabled: 1`, `bpf_jit_harden: 2`, `ptrace_scope: 2`, `io_uring_disabled: 2`, `panic_on_oops: 1`, `ip_forward: false` + `rp_filter=1`); `system_disable_msr: false`; `system_disable_ntfs3: false`; `system_go_env_sudoers: false` (opt-out of preserving `GOTMPDIR` across `sudo`).
  - `/var/tmp` `nosuid,nodev,noexec` (only if separate mountpoint); `/boot` `ro` (P5 `/proc` `hidepid` in P5.4); `iommu.strict=1`, `efi=disable_early_pci_dma`, `intremap=on` (`sys_lockdown`); USBGuard per-YubiKey `hash`+`serial`+interface pinning and `PresentDevicePolicy=apply-policy`; `usb-protection-level='always'`; GDM `WaylandEnable=true` (skip on `desktop_environment == 'i3'`); NM `wifi-sec.pmf=3` and WPA3-SAE-only.
  - **Debian firewall parity (`system_debian_firewall_enabled: false`):** Install/manage unified `firewalld` (nftables backend) on Debian so `firewall.yml`, `nm.yml`, `packages`, and `smoke-test.sh` share one policy without Tailscale/container split-brain.
- **Verify:** New smoke checks `fwupd-hsi` (`fwupdmgr security` HSI + AMD TSME/Intel TME/Boot Guard + UEFI `dbx`, single owner here) and `bolt-security-level`; updated `usbguard-ipc-groups` / `usbguard-yubikey-rule` (`scripts/smoke-test.sh:2803-2804`) and `molecule/shared/verify-smoke.yml:72-73`; [scripts/test-sysctl-template.py](../scripts/test-sysctl-template.py), [scripts/test-usb-add.py](../scripts/test-usb-add.py).

### P4.3 (PR-4c) Browsers and macOS Platform Hardening

**Chunks:** `chrome`, `desktop` (`verify_macos:` for macOS), new `firefox` chunk (Linux-only; see §10 plumbing)

- **Default:**
  - **Chrome ([roles/desktop/tasks/chrome.yml](../roles/desktop/tasks/chrome.yml), [roles/desktop/files/chrome.py](../roles/desktop/files/chrome.py), `parse-config.py:290-374`):**
    - Keep `HttpsOnlyMode: force_balanced_enabled` and `AutofillAddressEnabled: false` in `desktop_chrome_policies_recommended` (still active in Chrome 158 and compatible with macOS scalar `defaults` checks; target list-of-dicts `AutofillSettings` for Linux `desktop_chrome_policies_enforced`).
    - Place the newly added **mandatory-only** (`can_be_recommended: false`) policies in **`desktop_chrome_policies_enforced`** (`/etc/opt/chrome/policies/managed/laptop-setup.json`, Linux personal hosts only; macOS without MDM supports recommended policies only): `DefaultWebUsbGuardSetting: 2`, `DefaultWebHidGuardSetting: 2`, `DefaultSerialGuardSetting: 2`, `DefaultWebBluetoothGuardSetting: 2`, `DefaultFileSystemReadGuardSetting: 2`, `WebRtcIPHandling` (valid enum strings), `SitePerProcess: true`, `EncryptedClientHelloEnabled: true`, `TLS13EarlyDataEnabled: false`.
    - Sync type/enum checks in `chrome.yml`, `parse-config.py`, `chrome.py`, `test-chrome.py:1082-1091`, and `test-config-parser.py`.
  - **Excluded:** Never set `RemoteDebuggingAllowed: false` (breaks `playwright-cli` on Linux; rely on `chrome-debug-port`), removed `SSLVersionMin`, or removed **`PostQuantumKeyAgreementEnabled`** (removed after Chrome 145/146; ML-KEM-768 PQ TLS is permanently enabled).
  - **Firefox (new `roles/desktop/tasks/firefox.yml`, `firefox` chunk with `nosudo: false`, `become: true`, `tags: [become]`, `is_linux and profile == 'personal' and not csb_detected`; never touch `/Applications/Firefox.app` on macOS):**
    - Deploy `{"policies": {...}}` to `/etc/firefox/policies/policies.json` when `desktop_firefox_manage: true` (removing managed `policies.json` + state file when `false`) with `"PostQuantumKeyAgreementEnabled": true`, `"HttpsOnlyMode": "enabled"`, and `"DisableTelemetry": true`.
    - Because Firefox reads a single `policies.json`, check `/etc/firefox/policies/policies.json` plus distribution paths (`/usr/lib64/firefox/distribution/policies.json`, `/usr/share/firefox-esr/distribution/policies.json`) and fail closed against a tracked SHA-256 state file if an unmanaged policy file exists.
  - **macOS (`roles/desktop/`):** Reduce `sshd-launchd.plist.j2` `Instances` `42 -> 8`. In `aerospace.toml.j2:59`, keep immediate locking via `osascript` `Ctrl+Cmd+Q` (or call private `login.framework` `SACLockScreenImmediate` via `/usr/bin/python3 -c 'import ctypes; ...'`), optionally chaining `; sleep 0.5; pmset displaysleepnow` *after* locking so Desktop Macs (`desktop_macos_stay_unlocked: auto`) still lock.
- **Opt-In:**
  - Chrome `HttpsOnlyMode: force_enabled`, `ExtensionInstallBlocklist: ["*"]` + `ExtensionInstallAllowlist`, and `DnsOverHttpsMode: "secure"` paired with `DnsOverHttpsTemplates` validated against a tracked `desktop_chrome_doh_templates` allowlist in both `parse-config.py` and `chrome.yml` (`CHROME_URL_POLICY` does not match it; breaks Tailscale MagicDNS & captive portals).
  - Firefox `desktop_firefox_cnsa2_enabled: false` (`"CNSA2KeyAgreementEnabled": true` for ML-KEM-1024 — version-probed `>= 154` and non-ESR, since ESR is `false`), plus optional `"DNSOverHTTPS"` and `"ExtensionSettings"`.
  - macOS `desktop_macos_pf_enabled: false` (all 3 persistence pieces: `/etc/pf.anchors/com.laptop-setup` validated with `pfctl -nf` + mandatory `lo0`/`utun+`/`ssh_port` assertions, `blockinfile` anchor lines in `/etc/pf.conf`, and root-owned LaunchDaemon `/Library/LaunchDaemons/com.laptop-setup.pfctl.plist` running `/sbin/pfctl -E -f /etc/pf.conf` via `launchctl bootstrap system`, plus full teardown when `false`: `launchctl bootout`, remove plist/anchor/`pf.conf` block, `pfctl -f /etc/pf.conf`) and `desktop_macos_firewall_block_signed: false` (`socketfilterfw --setallowsigned off` + allowlist).
- **Verify:** New smoke check `macos-pf-ssh` (under `desktop.verify_macos:`, `PASS "not applicable"` on Linux/when off); [scripts/test-chrome.py](../scripts/test-chrome.py), [scripts/test-config-parser.py](../scripts/test-config-parser.py).

---

## 9. Phase 5 (P5) — Extreme Maximum-Margin Defenses (100% Opt-In)

### P5.1 Dual-Family 512-Bit Hash Baselines

- **Control:** Pair `sha512sum` + `openssl dgst -sha3-512` (or Python `hashlib.sha3_512` — zero external deps on Fedora/macOS, since `sha3sum`/`b3sum` are not installed by default) across `Makefile`, `scripts/`, `collections-dist/`, `packages`, and AIDE; register gitignored `scripts/vault-pass.sh.{sha512,sha3}` in `UNTRACKED_ALLOWED` (`parse-config.py:512-522`) and keep `packages_*_sha256` synced with `check_linting_ci_sync()`.
- **Threat hedged:** Hypothetical SHA-2 family break; doubles quantum collision margin over SHA-256 (§1).
- **Trade-off:** Extra baseline files and verification step.

### P5.2 Cascaded Multi-Family Encryption (Vault, Backups, LUKS2)

- **Control:** AND-nest vault/backups across PIV P-256 + ML-KEM-768/1024 + independent 256-bit AEAD (`AES-256-GCM`/`XChaCha20-Poly1305` or Classic McEliece). For LUKS2 authenticated encryption, use `--integrity-inline` (NVMe PI metadata requirements per §2) or default journaled `dm-integrity` (`hmac-sha512`, 4K sectors; `--integrity-no-journal` only if accepting power-loss corruption risk), plus optional nested `aes-xts-plain64` over `serpent-xts-plain64` using **independent keys and LUKS2 headers** (or `HW_OPAL`).
- **Threat hedged:** Simultaneous ECC + lattice break, `age` v1 128-bit ceiling, evil-maid disk ciphertext flipping, or an AES break.
- **Trade-off:** Vault: negligible. Authenticated LUKS2: requires reformat and disables TRIM/discards (§2); `dm-integrity` + Serpent adds 5–10x I/O overhead.

### P5.3 TLS 1.3-Only and Category-5 PQ-First

- **Control:** `FUTURE:ULTRA-PQ:NO-TLS12` (`protocol@TLS = TLS1.3`, also disables DTLS) with `P384-MLKEM1024` promoted ahead of `MLKEM768-X25519` (same on Debian `MinProtocol = TLSv1.3` + `*?SecP384r1MLKEM1024`); opt-in `~/.curlrc` (`tlsv1.3`, `tls13-ciphers`; never global `proto = =https` if using `http://localhost`); `fwupd` `OnlyTrustPostQuantumSignatures=true`.
- **Threat hedged:** All TLS 1.2 downgrade surface; Category-3 -> Category-5 PQ margin; PQ firmware verification.
- **Trade-off:** Breaks TLS 1.2 / RSA-2048 servers, DTLS, and non-PQ LVFS payloads; Category-5-first triggers MTU fragmentation and HRR on >99% of servers (§2).

### P5.4 Hardware RNG Distrust, No-Hibernation, Side-Channel Elimination, and `/proc` `hidepid`

- **Control:**
  - **Kernel RNG, memory & mitigations (extend [roles/system/files/kernel-cmdline.py](../roles/system/files/kernel-cmdline.py) `:28-63` + `test-kernel-cmdline.py`):** `random.trust_cpu=off random.trust_bootloader=off`, `init_on_alloc=1` (alongside existing `init_on_free=1`), `slab_nomerge`, `randomize_kstack_offset=on`, `mitigations=auto,nosmt`, `mds=full,nosmt`, `l1tf=full,force`, `tsx=off`, `gather_data_sampling=force`, `reg_file_data_sampling=on`, `lockdown=confidentiality`, `module.sig_enforce=1`, `kernel.modules_disabled=1`, `debugfs=off`, `usbcore.authorized_default=0`. The last two can block the keyboard or YubiKey at boot or stop needed drivers loading: give each its own toggle, a VM boot test and a GRUB-edit undo step.
  - **Hibernation & travel suspend:** `nohibernate` + `/etc/systemd/sleep.conf.d/99-no-hibernate.conf` (`AllowHibernation=no`); opt-in travel lid-switch `HandleLidSwitch=poweroff` (or `luksSuspend`) to eliminate S3/s2idle RAM key retention.
  - **`/proc` isolation:** Opt-in `/proc` `hidepid=invisible,gid=<fixed-numeric-gid>` (`sysusers.d` `proc` group with fixed numeric GID for early-boot `fstab` reliability, `SupplementaryGroups=proc` drop-ins for non-root daemons inspecting `/proc` such as `polkitd`, `rtkit-daemon`, `dbus-broker`, and `upower`; requires VM verification with rootless `podman` and GNOME/Sway before enabling).
- **Threat hedged:** Subverted hardware RNG; RAM key dump via hibernation/suspend; SMT cache-timing side channels; root kernel-memory reads; cross-user process inspection.
- **Trade-off:** `nosmt`: ~15–30% multi-core loss; `confidentiality`: breaks `bpftrace`; `modules_disabled=1`: blocks runtime module loads until reboot; `nohibernate`/travel `poweroff`: disables S4/S3 convenience; `hidepid` may affect rootless containers.

### P5.5 Boot-Chain Ownership and TPM-Sealed Credentials

- **Control:** Self-owned Secure Boot PK/KEK/db (`sbctl` — note: **not** in official Fedora repos; requires third-party COPR or Go source build from `github.com/foxboron/sbctl`) + signed Unified Kernel Images (install `systemd-ukify` for `ukify`/`systemd-measure`, eliminating `/boot/grub2/grub.cfg` + GRUB PBKDF2); TPM2 signed PCR 11 (`--tpm2-public-key`/`--tpm2-signature`) + PCR 0+7+14 + `--tpm2-with-pin=yes`; `systemd-creds encrypt --with-key=host+tpm2` (`LoadCredentialEncrypted=`) for local service secrets; `fs-verity`/IMA/`fapolicyd` on non-CSB Fedora; SELinux `staff_u` + strict booleans.
- **Threat hedged:** Microsoft 3rd-party UEFI CA trust, `/boot` tampering, offline/online userspace tampering, and plaintext service credentials.
- **Trade-off:** High setup & firmware recovery complexity; requires kernel-install UKI hook and out-of-repo `sbctl`.

### P5.6 Cryptographic Privilege Separation for Autonomous AI Agents

- **Control:** Run bypass-mode agents (and `agent-getty`/`remoteControlAtStartup`) under dedicated unprivileged UIDs or microVMs (`bubblewrap`/KVM) with zero access to `~/.ssh`, `$SSH_AUTH_SOCK`, `~/.gnupg`, `~/.config/gh`, `~/.kube`, `podman.sock`, `libvirt`, keyring D-Bus, or `~/.zshrc`; broker narrow credentials and anchor local integrity manifests (`agent-manager/files.sha256`, `meta.sum`, `native-messaging-hosts.json`) to root/TPM.
- **Threat hedged:** Prompt-injected bypass-mode agents or hijacked web sessions stealing keys or forging same-UID baselines.
- **Trade-off:** Requires brokered git/API/container proxies.

### P5.7 2026–2028 Standards Watchlist (Capability-Gated)

- **Control:** Probe-gate OpenSSH `ssh-mldsa44-ed25519` (10.6+), OpenPGP v6 (RFC 9580) + ML-DSA-65/87 RPM/Git signing, NIST HQC (code-based KEM backup), FIDO2 CTAP 2.2+ hardware ML-KEM/ML-DSA YubiKeys, and Git `objectFormat=sha256`.
- **Threat hedged:** Full PQ authentication and code signing as upstream ecosystems ship.
- **Trade-off:** Zero cost today — activates only when capability probes succeed.

---

## 10. Per-PR Invariant Checklist, Smoke-Check Index, and Rollout Order

### Mandatory Per-PR Invariant Gate

1. **[scripts/check-vars-sync.py](../scripts/check-vars-sync.py):** Add every new `system_*` var defined in `group_vars/all/vars.yml` (non-`None`) to `REQUIRED_KEYS` + mirror in [roles/system/defaults/main.yml](../roles/system/defaults/main.yml); register cross-role mirrors (`ssh_kex_pq_only`, `ssh_pubkey_hardware_only`, `system_tailscale_firewall_zone`, `dotfiles_ssh_agent_no_providers`, `distrobox_oc_sha256` <-> `packages_oc_sha256`, `bootstrap-hooks.py` <-> `packages_gitleaks_*`); keep `check_linting_ci_sync()` synced with `linting.yml`.
2. **[scripts/parse-config.py](../scripts/parse-config.py) & [scripts/test-chrome.py](../scripts/test-chrome.py):** Sync `CHROME_POLICIES` + `desktop_chrome_doh_templates` allowlist + `test-chrome.py:1082-1091` policy-pref/doc checks; add new notes binaries to `FIXED_EXECUTABLE_KEYS`; register gitignored dual-hash baselines in `UNTRACKED_ALLOWED`.
3. **Hash baselines:** Regenerate `.sha256` (and P5.1 dual) baselines in the same commit as any covered script/`Makefile` edit; keep `test-hook-baselines.py` green.
4. **[group_vars/all/rollout.yml](../group_vars/all/rollout.yml), [scripts/test-rollout.py](../scripts/test-rollout.py) & [docs/rollout-recovery.md](../docs/rollout-recovery.md):**
   - Register every new path in `paths:`, every new Linux check in `verify:`, and every new macOS check in **`desktop.verify_macos:`** (never `desktop.verify:`, per `test-rollout.py:548`); use literal `record "<check>" "PASS"` lines (`test-rollout.py:65-80`) returning `PASS "not applicable (...)"` when opt-in/absent/CSB.
   - Tag every task in any new `roles/system/tasks/*.yml` file with its `sys_*` chunk tag (`test-rollout.py:272-286`); update `test-rollout.py:105` (PR-3c libvirt) and `:256-270` (PR-1c Tailscale) in lockstep.
   - When adding the `firefox` chunk (PR-4c), update all 4 places: `rollout.yml` (`risk: medium`, `requires: [desktop]`, `linux_only: true`, `nosudo: false`), `test-rollout.py:250` (`'firefox': 'desktop'`), `test-rollout.py:534` (`LINUX_ROLES`), and `## firefox` in `docs/rollout-recovery.md`.
   - Document exact offline console undo steps for every opt-in/system change in `docs/rollout-recovery.md` (including `99-coredump.conf` + reboot, `IPCAccessControl.d/:wheel`, `block-out-dns.xml` + `nmcli`, `vpn-tailscale`, `pam_u2f`, and `backup.sh --encrypt` decrypt).
5. **Pre-commit validation:** Run focused `.venv/bin/python3 scripts/test-*.py` (with fail-closed regression tests), `make gate`, and affected Molecule scenarios (`fedora`, `rocky`, `debian`, `macos`, `container-offline`, `packages-binaries`, `vm`).

### Smoke-Check Index ([scripts/smoke-test.sh](../scripts/smoke-test.sh))

- **New checks:** `dconf-profile` (PR-0b), `yubikey-eucleak-firmware` (PR-0c), `ssh-pq-kex-only` (PR-1a), `mullvad-pq` / `mullvad-daita` / `tailscale-pq-version` (PR-1c), `chrony-nts-aead-15` / `ca-anchors-audit` / `macos-encrypted-dns` (PR-1d), `grub-cfg-mode` (PR-2a), `luks-crypto-params` / `macos-filevault` / `macos-sip` / `macos-gatekeeper` / `macos-keychain-lock` (PR-2b), `rpm-keyring-audit` (PR-3b), `journald-fss` (PR-4a), `fwupd-hsi` / `bolt-security-level` (PR-4b), `macos-pf-ssh` (PR-4c).
- **Updated checks:** `notes-transcrypt` (PR-0d), `sshd-algorithms` / `macos-remote-access` (PR-1a), `crypto-policy` (PR-1b), `tailscale-trusted-zone` / `firewall-tailscale-permanent` / `firewall-tailscale-zone` (PR-1c), `chrony-nts-active` (PR-1d, when `cmdport` disabled), `yescrypt-cost` / `authselect-check` (PR-2a), `luks-encryption` (PR-2b), `codex-work-login` (PR-2c, when `keyring` enabled), `usbguard-ipc-groups` / `usbguard-yubikey-rule` (PR-4b).

### Owner Rollout Order (Matches `rollout_catalog` Dependencies)

1. **User/container chunks (soak 3–7 days):** `packages` -> `ssh_client` -> `dotfiles` -> `desktop` -> `agents` -> `drive_sync` -> `repos` -> `containers` -> `distrobox` -> `chrome` -> `firefox` (once added in PR-4c; both `risk: medium` stay after `low` chunks in `rollout.yml`) -> `login_shell` (plus `redhat` on work hosts).
2. **System chunks one at a time** (`make plan CHUNK=x` -> `make apply CHUNK=x` -> `make verify CHUNK=x`): `repos_dnf` -> `sys_baseline` -> `sys_sysctl` -> `sys_time_dns` -> `sys_optional` -> `sys_mounts` -> `sys_lockdown` -> `sys_auditd` -> `sys_usbguard` -> `sys_signin` -> `ssh_authorized_keys` -> `sys_remote_access`. Keep a second local console session open for SSH/PAM/firewall/USBGuard and reboot where [docs/rollout-plan.md](../docs/rollout-plan.md) says to (including after `sys_baseline` and `sys_usbguard`) and after `sys_lockdown`.

---

## 11. Open Decisions Before Implementation

| # | Decision | Options | Recommendation |
| --- | --- | --- | --- |
| **1** | **P0.4 `notes` encryption backend** | **A:** Static Go `notes-crypt` binary (single 256-bit repo key wrapped by `age1tagpq1...`, `XChaCha20-Poly1305` + path AAD, Linux `keyctl`/tmpfs + macOS Keychain); **B:** Expand `sops` to personal profile and wrap notes as structured files | **Option A** (transparent Markdown, zero Python/OpenSSL deps, 1 touch/session, no diff churn) |
| **2** | **P0.3 `chrome-bookmarks/*.age` location** | Move to private `laptop-secrets` (via `CHROME_BOOKMARKS_STORE`) vs. keep in this public repo after PQ re-encryption | **Move to private `laptop-secrets`** (eliminates public HNDL target) |
| **3** | **P0.2 `scripts/backup.sh` default encryption** | Keep `--encrypt`/`BACKUP_ENCRYPT=1` opt-in (or auto-enable only when a recipients file is configured) vs. require encryption whenever `age` is installed | **Auto-enable only when recipients file configured; opt-in otherwise** (preserves fresh-machine pre-vault backups and unit tests) |
| **4** | **P3.1 `.gpg-enforcement` key rotation** | Manual owner prerequisite: enroll **>= 2 independent hardware signing keys** (primary + backup YubiKey in `allowed_signers` + GPG subkeys/offline master backup) and replace placeholder `collections-dist/signing-key.asc` + `SHA256SUMS.asc` before PR-3a | **Complete >= 2-key rotation first**, then merge PR-3a removing `SKIP_GPG_VERIFY: "1"` |
| **5** | **Opt-in P1/P4/P5 personal-host profile** | Choose which opt-ins to enable in `config.yml`: `FUTURE:ULTRA-PQ`, `ssh_kex_pq_only`, `vpn-tailscale`, `system_pam_u2f_enabled`, `packages_libvirt_add_user_group: false`, and P5.1–P5.6 controls | **Stage per chunk** after P0 lands and soaks |
