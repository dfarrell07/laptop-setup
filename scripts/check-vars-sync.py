#!/usr/bin/env python3
"""Verify security hardening variables are present and have expected types in
group_vars/all/vars.yml, which is the single source of truth for these values.

group_vars/all/vars.yml is authoritative for full-playbook runs (precedence 5).
roles/system/defaults/main.yml duplicates them so the system role is standalone-invocable
in molecule (which generates a temp inventory that does not load project group_vars).

Also verifies that pipx version pins in roles/packages/defaults/main.yml satisfy
the specifier ranges in requirements-test.txt, keeping the two files in sync.

Further checks: cross-role mirror vars (CROSS_ROLE_MIRROR_KEYS) match vars.yml in
each listed role defaults file; distrobox_* tool versions in molecule/ match the
packages defaults (oc, golangci-lint, subctl, plus the oc stub in container/prepare.yml);
every system_* key in vars.yml is listed in REQUIRED_KEYS; and gitleaks/actionlint/zizmor versions and SHA256s in
linting.yml match the packages defaults.
"""
import re
import sys
import pathlib
import json
import yaml
from packaging.version import Version
from packaging.requirements import InvalidRequirement, Requirement

REPO_ROOT = pathlib.Path(__file__).parent.parent
VARS_FILE = REPO_ROOT / "group_vars/all/vars.yml"
SYSTEM_DEFAULTS_FILE = REPO_ROOT / "roles/system/defaults/main.yml"
PACKAGES_DEFAULTS_FILE = REPO_ROOT / "roles/packages/defaults/main.yml"
REQUIREMENTS_FILE = REPO_ROOT / "requirements-test.txt"
MOLECULE_DIR = REPO_ROOT / "molecule"
LINTING_CI_FILE = REPO_ROOT / ".github/workflows/linting.yml"

# Cross-role mirror: vars.yml is authoritative; these role defaults must match.
# Checked so standalone molecule invocations use the same defaults as full playbook runs.
CROSS_ROLE_MIRROR_KEYS = {
    "containers_registry_login_hosts": [REPO_ROOT / "roles/containers/defaults/main.yml",
                                       REPO_ROOT / "roles/dotfiles/defaults/main.yml"],
    "ssh_rh_git_key_enabled": [REPO_ROOT / "roles/ssh/defaults/main.yml"],
    "notes_transcrypt_enabled": [REPO_ROOT / "roles/notes/defaults/main.yml"],
    "codex_work_login_enabled": [REPO_ROOT / "roles/codex/defaults/main.yml"],
    "acli_login_enabled": [REPO_ROOT / "roles/claude/defaults/main.yml"],
    "swarm_gh_token_enabled": [REPO_ROOT / "roles/claude/defaults/main.yml"],
    "containers_registry_login_enabled": [REPO_ROOT / "roles/containers/defaults/main.yml"],
    "drive_sync_oauth_enabled": [REPO_ROOT / "roles/drive_sync/defaults/main.yml"],
    "drive_sync_seed_tokens": [REPO_ROOT / "roles/drive_sync/defaults/main.yml"],
    # Standalone ssh and system role invocations need the same accepted-algorithms list.
    "ssh_pubkey_accepted_algorithms": [
        REPO_ROOT / "roles/ssh/defaults/main.yml",
        REPO_ROOT / "roles/system/defaults/main.yml",
    ],
    "profile": [
        REPO_ROOT / "roles/claude/defaults/main.yml",
        REPO_ROOT / "roles/dotfiles/defaults/main.yml",
        REPO_ROOT / "roles/drive_sync/defaults/main.yml",
        REPO_ROOT / "roles/git_repos/defaults/main.yml",
        REPO_ROOT / "roles/packages/defaults/main.yml",
        REPO_ROOT / "roles/repos_dnf/defaults/main.yml",
        REPO_ROOT / "roles/ssh/defaults/main.yml",
        REPO_ROOT / "roles/system/defaults/main.yml",
    ],
    "packages_install_binaries": [
        REPO_ROOT / "roles/claude/defaults/main.yml",
        REPO_ROOT / "roles/codex/defaults/main.yml",
        REPO_ROOT / "roles/distrobox/defaults/main.yml",
        REPO_ROOT / "roles/grok/defaults/main.yml",
        REPO_ROOT / "roles/packages/defaults/main.yml",
    ],
    # The macOS bar and borders: the desktop role runs them, the packages role builds them only when on
    "desktop_macos_bar": [
        REPO_ROOT / "roles/desktop/defaults/main.yml",
        REPO_ROOT / "roles/packages/defaults/main.yml",
    ],
    "claude_personal2_instance_enabled": [
        REPO_ROOT / "roles/claude/defaults/main.yml",
        REPO_ROOT / "roles/dotfiles/defaults/main.yml",
    ],
    "antigravity_personal2_enabled": [
        REPO_ROOT / "roles/antigravity/defaults/main.yml",
        REPO_ROOT / "roles/dotfiles/defaults/main.yml",
    ],
    "codex_personal2_enabled": [
        REPO_ROOT / "roles/codex/defaults/main.yml",
        REPO_ROOT / "roles/dotfiles/defaults/main.yml",
    ],
    "desktop_macos_borders": [
        REPO_ROOT / "roles/desktop/defaults/main.yml",
        REPO_ROOT / "roles/packages/defaults/main.yml",
    ],
    "desktop_macos_agent_prefix": [
        REPO_ROOT / "roles/desktop/defaults/main.yml",
        REPO_ROOT / "roles/packages/defaults/main.yml",
    ],
    "install_virtualization": [
        REPO_ROOT / "roles/packages/defaults/main.yml",
        REPO_ROOT / "roles/system/defaults/main.yml",
    ],
    "install_vpn": [
        REPO_ROOT / "roles/redhat/defaults/main.yml",
        REPO_ROOT / "roles/system/defaults/main.yml",
        REPO_ROOT / "roles/packages/defaults/main.yml",
    ],
    # The containers role creates the macOS podman machine; the dotfiles zshenv points DOCKER_HOST at its socket.
    "containers_macos_machine_name": [
        REPO_ROOT / "roles/containers/defaults/main.yml",
        REPO_ROOT / "roles/dotfiles/defaults/main.yml",
    ],
    # The containers role logs the machine's root in; the logins catalog checks it.
    "containers_macos_machine_registries": [
        REPO_ROOT / "roles/containers/defaults/main.yml",
        REPO_ROOT / "roles/dotfiles/defaults/main.yml",
    ],
    "is_linux": [
        REPO_ROOT / "roles/claude/defaults/main.yml",
        REPO_ROOT / "roles/containers/defaults/main.yml",
        REPO_ROOT / "roles/desktop/defaults/main.yml",
        REPO_ROOT / "roles/distrobox/defaults/main.yml",
        REPO_ROOT / "roles/dotfiles/defaults/main.yml",
        REPO_ROOT / "roles/packages/defaults/main.yml",
    ],
    "is_macos": [
        REPO_ROOT / "roles/claude/defaults/main.yml",
        REPO_ROOT / "roles/desktop/defaults/main.yml",
        REPO_ROOT / "roles/dotfiles/defaults/main.yml",
        REPO_ROOT / "roles/packages/defaults/main.yml",
    ],
    "is_dnf": [
        REPO_ROOT / "roles/containers/defaults/main.yml",
        REPO_ROOT / "roles/packages/defaults/main.yml",
        REPO_ROOT / "roles/system/defaults/main.yml",
        REPO_ROOT / "roles/desktop/defaults/main.yml",
    ],
    "is_apt": [
        REPO_ROOT / "roles/desktop/defaults/main.yml",
        REPO_ROOT / "roles/packages/defaults/main.yml",
    ],
    "packages_bpfman_enabled": [
        REPO_ROOT / "roles/packages/defaults/main.yml",
        REPO_ROOT / "roles/system/defaults/main.yml",
    ],
    "repo_gh_cli": [
        REPO_ROOT / "roles/repos_dnf/defaults/main.yml",
        REPO_ROOT / "roles/packages/defaults/main.yml",
    ],
    "repo_google_chrome": [
        REPO_ROOT / "roles/repos_dnf/defaults/main.yml",
    ],
    "repo_google_cloud_sdk": [
        REPO_ROOT / "roles/repos_dnf/defaults/main.yml",
    ],
    "repo_mullvad": [
        REPO_ROOT / "roles/repos_dnf/defaults/main.yml",
    ],
    "repo_redhat": [
        REPO_ROOT / "roles/repos_dnf/defaults/main.yml",
    ],
    "repo_rpmfusion_free": [
        REPO_ROOT / "roles/repos_dnf/defaults/main.yml",
    ],
    "repo_rpmfusion_nonfree": [
        REPO_ROOT / "roles/repos_dnf/defaults/main.yml",
    ],
    "repo_tailscale": [
        REPO_ROOT / "roles/repos_dnf/defaults/main.yml",
        REPO_ROOT / "roles/packages/defaults/main.yml",
    ],
    "ssh_signing_key_basename": [
        REPO_ROOT / "roles/ssh/defaults/main.yml",
        REPO_ROOT / "roles/dotfiles/defaults/main.yml",
    ],
    "dotfiles_ssh_hardware_key_basename": [
        REPO_ROOT / "roles/dotfiles/defaults/main.yml",
        REPO_ROOT / "roles/ssh/defaults/main.yml",
    ],
    "dotfiles_ssh_redhat_key_basename": [
        REPO_ROOT / "roles/dotfiles/defaults/main.yml",
        REPO_ROOT / "roles/ssh/defaults/main.yml",
    ],
    "ssh_ciphers": [
        REPO_ROOT / "roles/system/defaults/main.yml",
        REPO_ROOT / "roles/dotfiles/defaults/main.yml",
    ],
    "ssh_macs": [
        REPO_ROOT / "roles/system/defaults/main.yml",
        REPO_ROOT / "roles/dotfiles/defaults/main.yml",
    ],
    "ssh_kex_algorithms": [
        REPO_ROOT / "roles/system/defaults/main.yml",
    ],
    "ssh_host_key_algorithms": [
        REPO_ROOT / "roles/system/defaults/main.yml",
    ],
    "is_rhel": [
        REPO_ROOT / "roles/redhat/defaults/main.yml",
    ],
    "fapolicyd_enforcing": [
        REPO_ROOT / "roles/distrobox/defaults/main.yml",
    ],
    "needs_container_tier": [
        REPO_ROOT / "roles/dotfiles/defaults/main.yml",
        REPO_ROOT / "roles/packages/defaults/main.yml",
    ],
    "is_fedora": [
        REPO_ROOT / "roles/redhat/defaults/main.yml",
        REPO_ROOT / "roles/repos_dnf/defaults/main.yml",
    ],
    "csb_detected": [
        REPO_ROOT / "roles/redhat/defaults/main.yml",
        REPO_ROOT / "roles/repos_dnf/defaults/main.yml",
    ],
    "csb_rhel": [
        REPO_ROOT / "roles/claude/defaults/main.yml",
        REPO_ROOT / "roles/packages/defaults/main.yml",
        REPO_ROOT / "roles/redhat/defaults/main.yml",
        REPO_ROOT / "roles/repos_dnf/defaults/main.yml",
    ],
    "network_proxied": [
        REPO_ROOT / "roles/packages/defaults/main.yml",
        REPO_ROOT / "roles/system/defaults/main.yml",
    ],
    "proxy_url": [
        REPO_ROOT / "roles/packages/defaults/main.yml",
        REPO_ROOT / "roles/system/defaults/main.yml",
    ],
    "ssh_port": [
        REPO_ROOT / "roles/system/defaults/main.yml",
        REPO_ROOT / "roles/dotfiles/defaults/main.yml",
    ],
}

# molecule files intentionally set distrobox_oc_version to a non-release value
# (e.g. "0.0.0-offline-test") to exercise rescue/degradation paths — skip them.
_OC_VERSION_SKIP = {
    MOLECULE_DIR / "shared" / "offline-vars.yml",
}

# Mapping from Ansible var name to pip package name as it appears in requirements-test.txt.
PIPX_VERSION_VARS = {
    "packages_yamllint_version": "yamllint",
    "packages_ansible_lint_version": "ansible-lint",
}

# These must be present in vars.yml with the expected Python type.
REQUIRED_KEYS = {
    "system_tmout": int,
    "system_faillock_deny": int,
    "system_faillock_unlock_time": int,
    "system_pwquality_minlen": int,
    "system_pwquality_difok": int,
    "system_pwquality_ucredit": int,
    "system_pwquality_lcredit": int,
    "system_pwquality_ocredit": int,
    "system_pwquality_dcredit": int,
    "system_pwquality_maxrepeat": int,
    "system_pwquality_maxsequence": int,
    "system_pwhistory_remember": int,
    "system_inactive_days": int,
    "system_pass_max_days": int,
    "system_pass_min_days": int,
    "system_pass_warn_age": int,
    "system_auditd_max_log_file": int,
    "system_auditd_num_logs": int,
    "system_umask": str,
    "system_bolt_enabled": str,
    "system_is_container": str,
    "system_firewall_manage_zone": str,
    "system_bluetooth_privacy": str,
    "system_disable_avahi": bool,
    "system_mask_nfs_server": bool,
    "system_mask_iscsi": bool,
    "system_init_on_free": bool,
    "system_faillock_even_deny_root": bool,
    "system_disable_sctp": bool,
    "system_disable_usb_storage": bool,
    "system_disable_udf": bool,
    "system_install_usbguard": bool,
    "system_tmp_noexec": bool,
    "system_journald_compress": str,
    "system_kernel_panic": int,
    "system_kernel_panic_on_oops": int,
    "system_kexec_load_disabled": int,
    "system_ptrace_scope": int,
    "system_sysrq": int,
    "system_bpf_jit_harden": int,
    "system_unprivileged_bpf_disabled": int,
    "system_perf_event_paranoid": int,
    "system_io_uring_disabled": int,
    "system_enable_ip_forward": bool,
    "is_dnf5": bool,
    "is_dnf": bool,
    "is_apt": bool,
    "csb_rhel": bool,
    "csb_detected": bool,
    "is_fedora": bool,
    "install_vpn": bool,
    "install_virtualization": bool,
    "network_proxied": bool,
    "proxy_url": str,
    "ssh_pubkey_accepted_algorithms": list,
}


def load_yaml(path):
    with open(path) as f:
        return yaml.safe_load(f) or {}


def parse_requirements(path):
    """Return a dict mapping pip package name to its SpecifierSet from requirements-test.txt."""
    result = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            # Drop inline comments, environment markers and line continuations.
            line = line.split(" #")[0].split(";")[0].rstrip(" \\").strip()
            if not line:
                continue
            try:
                req = Requirement(line)
            except InvalidRequirement:
                continue
            result[req.name] = req.specifier
    return result


def _fail_on_errors(errors, header, advice):
    """Print errors to stderr and exit 1; no-op when errors is empty."""
    if not errors:
        return
    print(f"ERROR: {header}", file=sys.stderr)
    for line in errors:
        print(line, file=sys.stderr)
    print(advice, file=sys.stderr)
    sys.exit(1)


def check_pipx_version_sync(packages_data):
    """Verify pipx version pins in packages defaults satisfy requirements-test.txt ranges."""
    req_specifiers = parse_requirements(REQUIREMENTS_FILE)

    errors = []
    for var_name, pip_pkg in PIPX_VERSION_VARS.items():
        pinned = packages_data.get(var_name)
        if pinned is None:
            errors.append(f"  MISSING: {var_name} not found in roles/packages/defaults/main.yml")
            continue
        pinned_str = str(pinned)
        specifier = req_specifiers.get(pip_pkg)
        if specifier is None:
            errors.append(
                f"  MISSING: {pip_pkg} not found in requirements-test.txt"
                f" (expected to match {var_name}={pinned_str!r})"
            )
            continue
        try:
            if Version(pinned_str) not in specifier:
                errors.append(
                    f"  MISMATCH: {var_name}={pinned_str!r} does not satisfy"
                    f" requirements-test.txt constraint {pip_pkg}{specifier}"
                )
        except Exception as exc:
            errors.append(f"  ERROR: could not parse version {pinned_str!r} for {var_name}: {exc}")

    return errors


def check_oc_version_sync(packages_data):
    """Verify distrobox_oc_version in molecule files matches packages_oc_version.

    molecule/shared/offline-vars.yml intentionally uses "0.0.0-offline-test" to
    trigger a 404 rescue path — it is excluded from this check.
    """
    expected = str(packages_data.get("packages_oc_version", ""))
    if not expected:
        return ["  MISSING: packages_oc_version not found in roles/packages/defaults/main.yml"]

    errors = []
    checked = 0

    for yml_file in sorted(MOLECULE_DIR.rglob("*.yml")):
        if yml_file in _OC_VERSION_SKIP:
            continue
        content = yml_file.read_text()
        for match in re.finditer(r'distrobox_oc_version:[ \t]*["\']?([^"\'\s#]+)["\']?', content):
            checked += 1
            found = match.group(1)
            if found != expected:
                errors.append(
                    f"  MISMATCH: {yml_file.relative_to(REPO_ROOT)}: "
                    f"distrobox_oc_version={found!r} != packages_oc_version={expected!r}"
                )
        unparsed = content.count("distrobox_oc_version:") - len(
            re.findall(r'distrobox_oc_version:[ \t]*["\']?[^"\'\s#]+', content))
        if unparsed:
            errors.append(f"  MISSING: {yml_file.relative_to(REPO_ROOT)}: distrobox_oc_version has no value")

    if not checked:
        errors.append("  MISSING: no distrobox_oc_version entries found under molecule/ (regex drift?)")

    # Also check the oc stub script in container/prepare.yml: its "Client Version"
    # echo (digit-first only; the kubectl stub is intentionally unversioned)
    # must match so comments stay accurate when packages_oc_version is bumped.
    prepare_file = MOLECULE_DIR / "container" / "prepare.yml"
    if prepare_file.exists():
        content = prepare_file.read_text()
        for match in re.finditer(r'Client Version:\s*(\d+\.\d+\.\d+)', content):
            found = match.group(1)
            if found != expected:
                errors.append(
                    f"  MISMATCH: {prepare_file.relative_to(REPO_ROOT)}: "
                    f"stub 'Client Version: {found}' != packages_oc_version={expected!r}"
                )

    # The distrobox role cannot see the packages defaults: its fallback literals must be the same pin.
    fallbacks = (REPO_ROOT / "roles/distrobox/defaults/main.yml").read_text()
    for name in ("packages_oc_version", "packages_oc_sha256"):
        match = re.search(rf"{name} \| default\('([^']+)'\)", fallbacks)
        if not match or match.group(1) != str(packages_data.get(name, "")):
            errors.append(f"  MISMATCH: roles/distrobox/defaults/main.yml: fallback for {name} differs from packages")

    return errors


def check_distrobox_version_sync(packages_data):
    """Verify distrobox_golangci_lint_version and distrobox_subctl_version in
    molecule files match packages_golangci_lint_version and packages_subctl_version.

    Unlike distrobox_oc_version, both vars carry real version strings in all
    molecule files (including offline-vars.yml), so no skip set is needed.
    """
    distrobox_version_vars = {
        "distrobox_golangci_lint_version": "packages_golangci_lint_version",
        "distrobox_subctl_version": "packages_subctl_version",
    }

    errors = []
    for distrobox_var, packages_var in distrobox_version_vars.items():
        expected = str(packages_data.get(packages_var, ""))
        if not expected:
            errors.append(
                f"  MISSING: {packages_var} not found in roles/packages/defaults/main.yml"
            )
            continue

        seen = 0
        for yml_file in sorted(MOLECULE_DIR.rglob("*.yml")):
            content = yml_file.read_text()
            pattern = rf'{re.escape(distrobox_var)}:[ \t]*["\']?([^"\'\s#]+)["\']?'
            for match in re.finditer(pattern, content):
                seen += 1
                found = match.group(1).lstrip("v")
                if found != expected:
                    errors.append(
                        f"  MISMATCH: {yml_file.relative_to(REPO_ROOT)}: "
                        f"{distrobox_var}={match.group(1)!r} != {packages_var}={expected!r}"
                    )
            if content.count(distrobox_var + ":") != len(re.findall(pattern, content)):
                errors.append(f"  MISSING: {yml_file.relative_to(REPO_ROOT)}: {distrobox_var} has no value")
        if not seen:
            errors.append(f"  MISSING: no {distrobox_var} entries found under molecule/ (regex drift?)")

    return errors


def check_linting_ci_sync(packages_data):
    """Verify binary versions and SHA256s in linting.yml match packages defaults.

    Extracts hardcoded version strings from tarball filenames (e.g.
    gitleaks_8.30.1_linux_x64.tar.gz) and SHA256 env var values
    (GITLEAKS_SHA256, ACTIONLINT_SHA256, ZIZMOR_SHA256) via regex, then
    asserts they match packages_gitleaks_version / packages_gitleaks_sha256,
    packages_actionlint_version / packages_actionlint_sha256, and
    packages_zizmor_version / packages_zizmor_sha256 in
    roles/packages/defaults/main.yml.
    """
    content = LINTING_CI_FILE.read_text()
    checks = [
        {
            "tool": "gitleaks",
            "version_pattern": r"gitleaks_(\d+\.\d+\.\d+)_linux_x64\.tar\.gz",
            "sha256_pattern": r"GITLEAKS_SHA256:\s*(\S+)",
            "packages_version_var": "packages_gitleaks_version",
            "packages_sha256_var": "packages_gitleaks_sha256",
        },
        {
            "tool": "actionlint",
            "version_pattern": r"actionlint_(\d+\.\d+\.\d+)_linux_amd64\.tar\.gz",
            "sha256_pattern": r"ACTIONLINT_SHA256:\s*(\S+)",
            "packages_version_var": "packages_actionlint_version",
            "packages_sha256_var": "packages_actionlint_sha256",
        },
        {
            "tool": "zizmor",
            "version_pattern": r"zizmor/releases/download/v(\d+\.\d+\.\d+)/",
            "sha256_pattern": r"ZIZMOR_SHA256:\s*(\S+)",
            "packages_version_var": "packages_zizmor_version",
            "packages_sha256_var": "packages_zizmor_sha256",
        },
    ]

    ci_rel = LINTING_CI_FILE.relative_to(REPO_ROOT)
    errors = []
    for check in checks:
        tool = check["tool"]

        ci_versions = set(re.findall(check["version_pattern"], content))
        if not ci_versions:
            errors.append(
                f"  MISSING: could not find {tool} version in {ci_rel}"
            )
            continue
        if len(ci_versions) > 1:
            errors.append(
                f"  MISMATCH: {tool} has differing versions in {ci_rel}:"
                f" {sorted(ci_versions)!r}"
            )
            continue
        ci_version = next(iter(ci_versions))

        ci_shas = set(re.findall(check["sha256_pattern"], content))
        if not ci_shas:
            errors.append(
                f"  MISSING: could not find {tool} SHA256 in {ci_rel}"
            )
            continue
        if len(ci_shas) > 1:
            errors.append(
                f"  MISMATCH: {tool} has differing SHA256 values in {ci_rel}:"
                f" {sorted(ci_shas)!r}"
            )
            continue
        ci_sha256 = next(iter(ci_shas))

        pkg_version = str(packages_data.get(check["packages_version_var"], ""))
        pkg_sha256 = str(packages_data.get(check["packages_sha256_var"], ""))

        if not pkg_version:
            errors.append(
                f"  MISSING: {check['packages_version_var']} not found in"
                " roles/packages/defaults/main.yml"
            )
        elif ci_version != pkg_version:
            errors.append(
                f"  MISMATCH: {tool} version: {ci_rel}={ci_version!r}"
                f" != {check['packages_version_var']}={pkg_version!r}"
            )

        if not pkg_sha256:
            errors.append(
                f"  MISSING: {check['packages_sha256_var']} not found in"
                " roles/packages/defaults/main.yml"
            )
        elif ci_sha256 != pkg_sha256:
            errors.append(
                f"  MISMATCH: {tool} SHA256: {ci_rel}={ci_sha256!r}"
                f" != {check['packages_sha256_var']}={pkg_sha256!r}"
            )

    return errors


def check_cross_role_mirror_keys(vars_data):
    """Verify cross-role mirror vars match vars.yml in all listed role defaults files."""
    errors = []
    for var_name, role_files in CROSS_ROLE_MIRROR_KEYS.items():
        expected = vars_data.get(var_name)
        if expected is None:
            errors.append(f"  MISSING: {var_name} not found in vars.yml")
            continue
        for role_file in role_files:
            role_data = load_yaml(role_file)
            if var_name not in role_data:
                errors.append(
                    f"  MISSING: {var_name} not found in"
                    f" {role_file.relative_to(REPO_ROOT)}"
                )
            elif role_data[var_name] != expected or type(role_data[var_name]) is not type(expected):
                errors.append(
                    f"  MISMATCH: {var_name}:"
                    f" vars.yml={expected!r}"
                    f" != {role_file.relative_to(REPO_ROOT)}={role_data[var_name]!r}"
                )
    return errors


def main():
    vars_data = load_yaml(VARS_FILE)
    packages_data = load_yaml(PACKAGES_DEFAULTS_FILE)

    errors = []
    secret_map_path = REPO_ROOT / "scripts/secret-vars.json"
    try:
        secret_map = json.loads(secret_map_path.read_text())
    except (OSError, ValueError):
        secret_map = {}
        errors.append(f"  MISSING OR INVALID: {secret_map_path.relative_to(REPO_ROOT)}")
    if not isinstance(secret_map, dict) or not secret_map or any(
            not isinstance(alias, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", alias)
            or not isinstance(field, str) or not re.fullmatch(r"vault_[a-z0-9_]+", field)
            for alias, field in secret_map.items()):
        errors.append("  INVALID: secret-vars.json must map former alias names to vault field names")
    else:
        for path in [VARS_FILE] + sorted((REPO_ROOT / "roles").glob("*/defaults/main.yml")):
            aliases_left = set(load_yaml(path)) & set(secret_map)
            if aliases_left:
                errors.append(f"  STALE: {path.relative_to(REPO_ROOT)} still defines former secret aliases: "
                              + ", ".join(sorted(aliases_left)))
    stale_vault_exprs = sorted(set(re.findall(r"\bvault_[A-Za-z0-9_]+\b", VARS_FILE.read_text())))
    if stale_vault_exprs:
        errors.append("  STALE: group_vars/all/vars.yml still references vault fields: "
                       + ", ".join(stale_vault_exprs))
    jinja_vault = re.compile(r"\{\{[^}]*\bvault_[A-Za-z0-9_]+\b[^}]*\}\}", re.DOTALL)
    var_files = [
        p for p in sorted((REPO_ROOT / "group_vars/all").glob("*.yml")) if p.name != "vault.yml"
    ] + sorted(REPO_ROOT.glob("roles/*/defaults/main.yml")) + sorted(REPO_ROOT.glob("roles/*/vars/main.yml"))
    for var_file in var_files:
        if jinja_vault.search(var_file.read_text()):
            errors.append(f"  STALE: {var_file.relative_to(REPO_ROOT)} still contains a Jinja vault_* expression")
    if errors:
        _fail_on_errors(errors, "vault alias policy is inconsistent:",
                        "Keep former aliases in scripts/secret-vars.json and read secrets through _secrets.")
    print("OK: former vault aliases are centrally reserved and vars.yml has no vault expressions")

    for key, expected_type in REQUIRED_KEYS.items():
        val = vars_data.get(key)
        if val is None:
            errors.append(f"  MISSING: {key} not found in vars.yml")
        elif not isinstance(val, expected_type) or (isinstance(val, bool) and expected_type is not bool):
            errors.append(
                f"  WRONG TYPE: {key}={val!r} expected {expected_type.__name__},"
                f" got {type(val).__name__}"
            )
    _fail_on_errors(
        errors,
        "group_vars/all/vars.yml missing or wrong-type security vars:",
        "vars.yml is the single source of truth for security hardening values "
        "(roles/system/defaults/main.yml mirrors them for standalone molecule use).",
    )
    print(f"OK: {len(REQUIRED_KEYS)} security hardening keys present and correctly typed in vars.yml")

    defaults_data = load_yaml(SYSTEM_DEFAULTS_FILE)
    defaults_errors = []
    for key in REQUIRED_KEYS:
        if key not in defaults_data:
            defaults_errors.append(f"  MISSING: {key} not found in roles/system/defaults/main.yml")
        elif defaults_data[key] != vars_data[key] or type(defaults_data[key]) is not type(vars_data[key]):
            defaults_errors.append(
                f"  MISMATCH: {key}: vars.yml={vars_data[key]!r}"
                f" != roles/system/defaults/main.yml={defaults_data[key]!r}"
            )
    _fail_on_errors(
        defaults_errors,
        "roles/system/defaults/main.yml missing or mismatched security vars"
        " (required mirror for standalone molecule runs):",
        "Update roles/system/defaults/main.yml to match vars.yml.",
    )
    print(
        f"OK: {len(REQUIRED_KEYS)} security hardening keys present and matching in"
        " roles/system/defaults/main.yml (molecule mirror)"
    )

    # The GRUB hash is vault-sourced in vars.yml but empty in standalone defaults.
    vault_sourced_keys = {"system_grub_password_hash"}
    # Every system_* key in vars.yml must be in REQUIRED_KEYS (shared baselines);
    # role-only tunables remain in roles/system/defaults/main.yml and need no mirror.
    uncovered = sorted(
        k for k in vars_data
        if k.startswith("system_") and k not in REQUIRED_KEYS and k not in vault_sourced_keys
    )
    _fail_on_errors(
        [f"  UNCHECKED: {k}" for k in uncovered],
        "Shared system baselines are missing from REQUIRED_KEYS:",
        "Add each shared baseline and its type to REQUIRED_KEYS so its role mirror is verified.",
    )

    _fail_on_errors(
        check_cross_role_mirror_keys(vars_data),
        "cross-role mirror vars in role defaults do not match vars.yml:",
        "Update the listed role defaults files to match group_vars/all/vars.yml.",
    )
    total_cross = sum(len(files) for files in CROSS_ROLE_MIRROR_KEYS.values())
    print(
        f"OK: {len(CROSS_ROLE_MIRROR_KEYS)} cross-role vars verified across"
        f" {total_cross} var/file pairs"
    )

    _fail_on_errors(
        check_pipx_version_sync(packages_data),
        "pipx version pins in roles/packages/defaults/main.yml"
        " do not satisfy requirements-test.txt ranges:",
        "Update packages_yamllint_version / packages_ansible_lint_version"
        " in roles/packages/defaults/main.yml to match the requirements-test.txt specifiers.",
    )
    print(f"OK: {len(PIPX_VERSION_VARS)} pipx version pins satisfy requirements-test.txt ranges")

    _fail_on_errors(
        check_oc_version_sync(packages_data),
        "distrobox_oc_version in molecule files does not match"
        " packages_oc_version in roles/packages/defaults/main.yml:",
        "Update distrobox_oc_version in the listed molecule files to match"
        " packages_oc_version, or bump packages_oc_version first.",
    )
    print(
        f"OK: distrobox_oc_version in molecule files matches"
        f" packages_oc_version={packages_data.get('packages_oc_version')!r}"
    )

    _fail_on_errors(
        check_distrobox_version_sync(packages_data),
        "distrobox tool versions in molecule files do not match"
        " packages defaults in roles/packages/defaults/main.yml:",
        "Update distrobox_golangci_lint_version / distrobox_subctl_version"
        " in the listed molecule files to match the packages defaults,"
        " or bump the packages defaults first.",
    )
    print(
        f"OK: distrobox_golangci_lint_version and distrobox_subctl_version in"
        f" molecule files match packages defaults"
        f" (golangci-lint={packages_data.get('packages_golangci_lint_version')!r},"
        f" subctl={packages_data.get('packages_subctl_version')!r})"
    )

    _fail_on_errors(
        check_linting_ci_sync(packages_data),
        "binary versions/SHA256s in .github/workflows/linting.yml"
        " do not match roles/packages/defaults/main.yml:",
        "Update packages_gitleaks_version/sha256, packages_actionlint_version/sha256,"
        " or packages_zizmor_version/sha256 in roles/packages/defaults/main.yml to match"
        " linting.yml, or bump linting.yml to match.",
    )
    print(
        f"OK: gitleaks, actionlint, zizmor versions and SHA256s match between"
        f" linting.yml and packages defaults"
        f" (gitleaks={packages_data.get('packages_gitleaks_version')!r},"
        f" actionlint={packages_data.get('packages_actionlint_version')!r},"
        f" zizmor={packages_data.get('packages_zizmor_version')!r})"
    )


if __name__ == "__main__":
    main()
