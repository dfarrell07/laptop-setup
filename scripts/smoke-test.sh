#!/bin/bash
# smoke-test.sh — post-provisioning verification for workstation Ansible playbook
# Usage: smoke-test.sh [--json] [--user-only|--system-only] [--profile work|personal] [--container <name>] [--only name[,name...]]
# Exit: 0 = all pass, 1 = any failures (with --only: any selected check not PASS, including checks that did not run)
set -euo pipefail

JSON=false USER_ONLY=false SYSTEM_ONLY=false CONTAINER="" PROFILE_OVERRIDE="" ONLY="" ONLY_LIST=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --json)      JSON=true; shift ;;
    --user-only) USER_ONLY=true; shift ;;
    --system-only) SYSTEM_ONLY=true; shift ;;
    --profile)
      [[ $# -ge 2 && "$2" =~ ^(work|personal)$ ]] || { echo "Error: --profile requires work or personal" >&2; exit 2; }
      PROFILE_OVERRIDE="$2"; shift 2 ;;
    --container) [[ $# -ge 2 ]] || { echo "Error: --container requires a value" >&2; exit 2; }; CONTAINER="$2"; shift 2 ;;
    --only)
      [[ $# -ge 2 && "$2" =~ ^[A-Za-z0-9_.-]+(,[A-Za-z0-9_.-]+)*$ ]] || { echo "Error: --only requires check names separated by commas" >&2; exit 2; }
      ONLY=",$2,"; ONLY_LIST="$2"; shift 2 ;;
    -h|--help)   printf 'Usage: %s [--json] [--user-only|--system-only] [--profile work|personal] [--container <name>] [--only name[,name...]]\nExit: 0 = all pass, 1 = any failures\n' "$0"; exit 0 ;;
    *)           echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

if $SYSTEM_ONLY && { $USER_ONLY || [[ -n "$CONTAINER" ]]; }; then
  echo "Error: --system-only cannot be combined with --user-only or --container" >&2
  exit 2
fi

IS_LINUX=true
[[ "$(uname -s)" == "Darwin" ]] && IS_LINUX=false
# Agent shells may lack the system folders; macOS checks call system_profiler and sysadminctl by name (appended: PATH wins)
$IS_LINUX || PATH="$PATH:/usr/sbin:/sbin"

if [[ -t 1 ]] && ! $JSON; then
  P="\033[32m" W="\033[33m" F="\033[31m" R="\033[0m"
else
  P="" W="" F="" R=""
fi

RESULTS=()
FAILURES=0
WARNS=0
SKIPS=0
ONLY_SEEN=","   # --only: names recorded so far
ONLY_NOT_PASS=0

record() { # name status [detail]
  local n="$1" s="$2" d="${3:-}"
  if [[ -n "$ONLY" ]]; then  # --only: record just the selected checks; a selected check that is not PASS fails the run
    case "$ONLY" in *",$n,"*) ;; *) return 0 ;; esac
    ONLY_SEEN="${ONLY_SEEN}${n},"
    [[ "$s" == PASS ]] || ONLY_NOT_PASS=$((ONLY_NOT_PASS + 1))
  fi
  # JSON-safe: drop other control bytes, then escape backslash, quote and common whitespace (name and detail)
  n="$(printf '%s' "$n" | LC_ALL=C tr -d '\000-\037\177')"; local nj="${n//\\/\\\\}"; nj="${nj//\"/\\\"}"
  d="$(printf '%s' "$d" | LC_ALL=C tr -d '\000-\010\013\014\016-\037\177')"
  local dj="${d//\\/\\\\}"; dj="${dj//$'\n'/\\n}"; dj="${dj//$'\t'/\\t}"; dj="${dj//$'\r'/\\r}"
  RESULTS+=("$(printf '{"name":"%s","status":"%s","detail":"%s"}' "$nj" "$s" "${dj//\"/\\\"}")")
  case "$s" in
    PASS) [[ "$JSON" != true ]] && printf "${P}PASS${R}  %s\n" "$n" ;;
    WARN) WARNS=$((WARNS + 1)); [[ "$JSON" != true ]] && printf "${W}WARN${R}  %s — %s\n" "$n" "$d" ;;
    FAIL) FAILURES=$((FAILURES + 1)); [[ "$JSON" != true ]] && printf "${F}FAIL${R}  %s — %s\n" "$n" "$d" ;;
    SKIP) SKIPS=$((SKIPS + 1)); [[ "$JSON" != true ]] && printf "SKIP  %s — %s\n" "$n" "$d" ;;
    *) echo "BUG: unknown record status '$s'" >&2; exit 99 ;;
  esac
  return 0  # recording a successful check must not trigger set -e
}

# Boolean firewalld queries: rc=1 means no, authorization errors mean unknown.
firewall_rule_check() {
  local name="$1" detail="$2" reply rc
  shift 2
  reply=$(firewall-cmd "$@" 2>&1) && rc=0 || rc=$?
  if [[ "$rc" -eq 253 || "$reply" =~ [Nn]ot[[:space:]_]*[Aa]uthorized|[Aa]ccess[._[:space:]]*[Dd]enied|[Pp]ermission[[:space:]]denied|[Aa]uthorization[[:space:]]failed ]]; then
    record "$name" "WARN" "firewalld query requires root (authorization denied)"
  elif [[ "$rc" -eq 0 ]]; then record "$name" "PASS"
  elif [[ "$rc" -eq 1 ]]; then record "$name" "FAIL" "$detail"
  else record "$name" "WARN" "firewalld query unavailable (rc=$rc)"; fi
}

# Detect profile from config.yml so work-only checks are correctly gated.
# 'profile' is an Ansible variable never exported to the shell; read it here.
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# Fresh checkouts have no machine-specific config; use role defaults. The readers below get a copy without a UTF-8 BOM,
# CR line endings or a value's !unsafe tag (for Ansible such a value is a plain string), and with only the last of a
# duplicated top-level key (Ansible keeps the last), removed where _cfg is unset.
_cfg=/dev/null _cfg_tmp=
if [[ -f "$SCRIPT_DIR/../config.yml" ]]; then
  if _cfg_tmp=$(mktemp "${TMPDIR:-/tmp}/smoke-cfg.XXXXXX" 2>/dev/null); then
    trap 'rm -f "$_cfg_tmp"' EXIT
    # A top-level key's block is its line and the lines up to the next key; only each key's last block is kept
    LC_ALL=C awk -v bom=$'\357\273\277' '
      NR == 1 && substr($0, 1, 3) == bom { $0 = substr($0, 4) }
      { sub(/\r$/, "") }
      match($0, /^[A-Za-z0-9_]+:/) && (length($0) == RLENGTH || substr($0, RLENGTH + 1, 1) ~ /[ \t]/) {
        key = substr($0, 1, RLENGTH - 1); v = substr($0, RLENGTH + 1)
        if (v ~ /^[ \t]+!unsafe$/) v = " "; else sub(/^[ \t]+!unsafe[ \t]+/, " ", v)
        $0 = key ":" v; n++; last[key] = n; owner[n] = key }
      { text[n + 0] = text[n + 0] $0 "\n" }
      END { for (i = 0; i <= n; i++) if (i == 0 || last[owner[i]] == i) printf "%s", text[i] }' \
      "$SCRIPT_DIR/../config.yml" >"$_cfg_tmp" 2>/dev/null || {
      echo "Error: cannot read $(cd "$SCRIPT_DIR/.." && pwd)/config.yml or copy it to ${TMPDIR:-/tmp}: no check ran" >&2; exit 2; }
    _cfg=$_cfg_tmp
  else
    _cfg_tmp='' _cfg="$SCRIPT_DIR/../config.yml"  # no temporary file: the file as it is
  fi
fi
# Readers for config.yml values that are not on/off toggles, on top-level keys (the last of a duplicate key wins):
#   _cfg_value KEY  the scalar, unquoted as YAML does ('' for null or absent; "#" inside quotes is kept)
#   _cfg_list KEY   a flow ([a, b], also over several lines) or block (- a) list, one item per line
# Values must be plain or quoted scalars or lists of them: anchors, aliases, block scalars (| >) and flow mappings are
# not read. POSIX awk and bash 3.2 only (BSD awk on macOS; Molecule runs this script alone, with no PyYAML).
_cfg_read() { # mode key
  LC_ALL=C awk -v mode="$1" -v k="$2:" '
    function ltrim(s) { sub(/^[ \t]+/, "", s); return s }
    # The scalar at the start of s (after any tag); R gets the rest of s. A plain scalar ends at " #", and in a flow
    # list (fl) at "," or "]". Quoted scalars take the escapes \" and \\ (double) or a doubled quote (single).
    function scalar(s, fl,   q, c, i, out) {
      s = ltrim(s); if (s ~ /^![^ \t]*[ \t]/) sub(/^![^ \t]*[ \t]+/, "", s)
      q = substr(s, 1, 1); out = ""
      if (q == "\"" || q == "\047") {
        for (i = 2; i <= length(s); i++) {
          c = substr(s, i, 1)
          if (c == q && q == "\047" && substr(s, i + 1, 1) == q) { out = out q; i++; continue }
          if (c == q) { R = substr(s, i + 1); return out }
          if (c == "\\" && q == "\"") { i++; c = substr(s, i, 1) }
          out = out c
        }
        R = ""; return out
      }
      for (i = 1; i <= length(s); i++) {
        c = substr(s, i, 1)
        if (c == "#" && (i == 1 || substr(s, i - 1, 1) ~ /[ \t]/)) break
        if (fl && (c == "," || c == "]")) break
        out = out c
      }
      R = substr(s, i); sub(/[ \t]+$/, "", out)
      if (out ~ /^(~|null|Null|NULL)$/) out = ""
      return out
    }
    function emit(s) { if (s != "") print s }
    { L[NR] = $0 }
    index($0, k) == 1 && (length($0) == length(k) || substr($0, length(k) + 1, 1) ~ /[ \t]/) { at = NR }
    END {
      if (!at) exit 1
      s = substr(L[at], length(k) + 1)
      if (mode == "value") { print scalar(s, 0); exit 0 }
      i = at; s = ltrim(s); sub(/^![^ \t]*$/, "", s); sub(/^![^ \t]*[ \t]+/, "", s) # a tag (!unsafe) before a list
      if (s == "" || s ~ /^#/) { # the list starts on a later line: "- item" lines or an indented flow list
        for (i = at + 1; i <= NR; i++) { s = ltrim(L[i]); if (s != "" && s !~ /^#/) break }
        if (i > NR) exit 0
        if (s ~ /^-([ \t]|$)/) {
          for (; i <= NR; i++) { s = ltrim(L[i]); if (s == "" || s ~ /^#/) continue
            if (s !~ /^-([ \t]|$)/) break
            emit(scalar(substr(s, 2), 0)) }
          exit 0
        }
        if (L[i] !~ /^[ \t]/) exit 0 # the next key: null
      }
      if (s !~ /^\[/) { emit(scalar(s, 0)); exit 0 }
      s = substr(s, 2)
      while (1) {
        s = ltrim(s)
        if (s == "" || s ~ /^#/) { if (++i > NR) break; s = L[i]; continue }
        c = substr(s, 1, 1)
        if (c == "]") break
        if (c == ",") { s = substr(s, 2); continue }
        emit(scalar(s, 1)); s = (R == s) ? substr(s, 2) : R
      }
    }' "$_cfg" 2>/dev/null
}
_cfg_value() { _cfg_read value "$1" || true; }
_cfg_list() { _cfg_read list "$1" || true; }
# A yes/no option as the templates write it (an unquoted yes or no is a YAML boolean there): a boolean word in any
# case is yes or no, anything else is lowercased; DEFAULT when the key is absent
_cfg_yes_no() { # KEY DEFAULT
  local v
  v=$(_cfg_read value "$1") || { printf '%s\n' "$2"; return 0; }
  v=$(printf '%s' "$v" | tr '[:upper:]' '[:lower:]')
  case $v in true|yes|on|1) echo yes ;; false|no|off|0) echo no ;; *) printf '%s\n' "$v" ;; esac
}
# --container @config (make smoke-test-container's default): the distrobox name config.yml sets, else fedora-dev
if [[ "${CONTAINER:-}" == @config ]]; then
  CONTAINER=$(_cfg_value container_name)
  [[ "$CONTAINER" =~ ^[A-Za-z0-9][A-Za-z0-9_-]*$ ]] || CONTAINER="fedora-dev"
fi
profile="work"
grep -qE '^profile:[[:space:]]*["'"'"']?personal["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && profile="personal"
[[ -z "$PROFILE_OVERRIDE" ]] || profile="$PROFILE_OVERRIDE"
# Root's registry logins in the podman machine (podman-machine-registry-login): the registries config.yml lists, else
# the role default (registry.redhat.io on the work profile, none on personal); none when registry logins are off
_pm_registries=""
if [[ "$(_cfg_yes_no containers_registry_login_enabled yes)" != no ]]; then
  if grep -q '^containers_macos_machine_registries:' "$_cfg" 2>/dev/null; then _pm_registries=$(_cfg_list containers_macos_machine_registries)
  elif [[ "$profile" == work ]]; then _pm_registries=registry.redhat.io; fi
fi
_codex_enabled=true
grep -qiE '^(codex_enabled|packages_install_binaries):[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)|^codex_install_method:[[:space:]]*["'"'"']?skip["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _codex_enabled=false
_grok_enabled=true
grep -qiE '^(grok_enabled|packages_install_binaries):[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _grok_enabled=false
_init_on_free=true
grep -qiE '^system_init_on_free:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _init_on_free=false
_tlp_enabled=false
grep -qiE '^system_tlp_enabled:[[:space:]]*["'"'"']?(true|yes|on|1)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _tlp_enabled=true
_bpfman_enabled=false
grep -qiE '^packages_bpfman_enabled:[[:space:]]*["'"'"']?(true|yes|on|1)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _bpfman_enabled=true
_containers_environment_d_enabled=false
grep -qiE '^containers_environment_d_enabled:[[:space:]]*["'"'"']?(true|yes|on|1)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _containers_environment_d_enabled=true
_notes_enabled=false
grep -qiE '^notes_enabled:[[:space:]]*["'"'"']?(true|yes|on|1)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _notes_enabled=true
_disable_bluetooth=true
grep -qiE '^system_disable_bluetooth:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _disable_bluetooth=false
_mask_nfs=true
grep -qiE '^system_mask_nfs_server:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _mask_nfs=false
_luks_discards=false
grep -qiE '^system_luks_discards_enabled:[[:space:]]*["'"'"']?(true|yes|on|1)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _luks_discards=true
_macos_always_on=false
# first number in the value, ignoring a trailing comment; base 10 even with a leading 0
_cfg_num() { awk -F: -v k="$1" '$1 == k {sub(/#.*/, "", $2); if (match($2, /[0-9]+/)) print substr($2, RSTART, RLENGTH)}' "$_cfg" 2>/dev/null || true; }
_idle_lock=$(_cfg_num desktop_wm_idle_lock_timeout)
_idle_display=$(_cfg_num desktop_wm_idle_display_timeout)
[[ "$_idle_lock" =~ ^[0-9]+$ ]] && _idle_lock=$((10#$_idle_lock)) || _idle_lock=3600
[[ "$_idle_display" =~ ^[0-9]+$ ]] && _idle_display=$((10#$_idle_display)) || _idle_display=3900
_macos_gnu_tools=true
grep -qiE '^dotfiles_macos_gnu_tools:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _macos_gnu_tools=false
_podman_machine=true
grep -qiE '^containers_macos_machine_enabled:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _podman_machine=false
_docker_shim=true
_launchd_gnu=true  # dotfiles_macos_launchd_gnu_tools: GUI apps get the GNU tools first too
grep -qiE '^dotfiles_macos_launchd_gnu_tools:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _launchd_gnu=false
grep -qiE '^containers_macos_docker_shim:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _docker_shim=false
_macos_auto_updates=true
grep -qiE '^desktop_macos_auto_updates:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _macos_auto_updates=false
_macos_python=$(awk -F: '/^dotfiles_macos_python:/{sub(/#.*/, "", $2); gsub(/[[:space:]"'"'"']/, "", $2); print $2}' "$_cfg" 2>/dev/null || true)
[[ "$_macos_python" =~ ^python@[0-9.]+$ ]] || _macos_python=python@3.14
_podman_machine_name=$(awk -F: '/^containers_macos_machine_name:/{sub(/#.*/, "", $2); gsub(/[[:space:]"'"'"']/, "", $2); print $2}' "$_cfg" 2>/dev/null || true)
[[ "$_podman_machine_name" =~ ^[A-Za-z0-9._-]+$ ]] || _podman_machine_name=podman-machine-default
# The AeroSpace.app version the packages role installs (macos-aerospace-app): config.yml, else the role default
_aerospace_want=$(_cfg_value packages_aerospace_version)
[[ -n "$_aerospace_want" ]] || _aerospace_want=$(awk -F'"' '/^packages_aerospace_version:/ {print $2; exit}' \
  "$SCRIPT_DIR/../roles/packages/defaults/main.yml" 2>/dev/null || true)
# a custom desktop_macos_always_on_pmset (a mapping) is not read: macos-always-on then says unknown
_macos_pmset_custom=false
grep -q '^desktop_macos_always_on_pmset:' "$_cfg" 2>/dev/null && _macos_pmset_custom=true
# tailscaled-daemon: the packages role brews tailscale when it is in packages_brew (the default list has it) or
# packages_extra_brew
_ts_wanted=true
if grep -q '^packages_brew:' "$_cfg" 2>/dev/null; then
  case $'\n'"$(_cfg_list packages_brew)"$'\n'"$(_cfg_list packages_extra_brew)"$'\n' in
    *$'\n'tailscale$'\n'*) ;; *) _ts_wanted=false ;; esac
fi
grep -qiE '^desktop_macos_always_on:[[:space:]]*["'"'"']?(true|yes|on|1)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _macos_always_on=true
# desktop_macos_stay_unlocked: auto (the model name decides, as in the desktop role), yes or no
_macos_stay_unlocked=$(_cfg_yes_no desktop_macos_stay_unlocked auto)
# absent: the role default; an empty list ([]) stays empty, as in the role
_macos_desktop_models=$(_cfg_read list desktop_macos_desktop_models) || _macos_desktop_models=$'Mac mini\nMac Studio\nMac Pro\niMac\niMac Pro'
_claude_mode=$(sed -nE 's/^claude_default_mode:[[:space:]]*["'\'']?([A-Za-z]+)["'\'']?.*/\1/p' "$_cfg" 2>/dev/null | tail -1)
_claude_mode=${_claude_mode:-bypassPermissions}
# Remote Login follows desktop_macos_always_on and Screen Sharing is off, unless config.yml sets them
_macos_remote_login=$_macos_always_on _macos_screen_sharing=false
grep -qiE '^desktop_macos_remote_login:[[:space:]]*["'"'"']?(true|yes|on|1)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _macos_remote_login=true
grep -qiE '^desktop_macos_remote_login:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _macos_remote_login=false
grep -qiE '^desktop_macos_screen_sharing:[[:space:]]*["'"'"']?(true|yes|on|1)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _macos_screen_sharing=true
grep -qiE '^desktop_macos_screen_sharing:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _macos_screen_sharing=false
_claude_sandbox=false
grep -qiE '^claude_sandbox_enabled:[[:space:]]*["'"'"']?(true|yes|on|1)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _claude_sandbox=true
_mask_iscsi=true
grep -qiE '^system_mask_iscsi:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _mask_iscsi=false
_usbguard_enabled=true
grep -qiE '^system_install_usbguard:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _usbguard_enabled=false
_disable_usb_storage=false
grep -qiE '^system_disable_usb_storage:[[:space:]]*["'"'"']?(true|yes|on|1)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _disable_usb_storage=true
_containers_policy_enabled=true
grep -qiE '^containers_policy_enabled:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _containers_policy_enabled=false
_containers_enforce_fqin=true
grep -qiE '^containers_enforce_fqin:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _containers_enforce_fqin=false
_mask_abrt=true
grep -qiE '^system_mask_abrt:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _mask_abrt=false
_rpmfusion_free=true
grep -qiE '^repo_rpmfusion_free:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _rpmfusion_free=false
_aide_enabled=false
grep -qiE '^system_aide_enabled:[[:space:]]*["'"'"']?(true|yes|on|1)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _aide_enabled=true
_setuid_scan_enabled=true
grep -qiE '^system_setuid_scan_enabled:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _setuid_scan_enabled=false
_devshm_noexec=true
grep -qiE '^system_devshm_noexec:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _devshm_noexec=false
_agent_fwd=$(_cfg_yes_no system_ssh_allow_agent_forwarding no)
[[ "$_agent_fwd" == yes ]] || _agent_fwd=no
_cfg_ssh_port=$(awk -F': ' '/^ssh_port:/{gsub(/[[:space:]"'"'"']/, "", $2); sub(/#.*$/, "", $2); print $2}' "$_cfg" 2>/dev/null)
[[ -z "$_cfg_ssh_port" ]] && _cfg_ssh_port="722"
# Validate ssh_port matches decimal format to prevent regex injection in grep patterns
if ! [[ "$_cfg_ssh_port" =~ ^[0-9]+$ ]]; then
  echo "ERROR: ssh_port in config.yml must be a plain decimal integer, got: $_cfg_ssh_port" >&2
  _cfg_ssh_port="722"
fi
# Read system_kernel_lockdown: key-present=use value (may be empty to opt out); key-absent=role default (integrity)
if grep -qE '^system_kernel_lockdown:' "$_cfg" 2>/dev/null; then
  _lockdown_intended=$(_cfg_value system_kernel_lockdown)
else
  _lockdown_intended="integrity"  # role default
fi
# Read desktop_sway_trackpoint_id if configured (for TrackPoint device validation)
_trackpoint_id=$(_cfg_value desktop_sway_trackpoint_id)
_desktop_terminal=$(awk -F': ' '/^desktop_terminal:/{gsub(/[[:space:]"'"'"']/, "", $2); sub(/#.*$/, "", $2); print $2}' "$_cfg" 2>/dev/null)
[[ -n "$_desktop_terminal" ]] || _desktop_terminal="alacritty"  # role default on Linux
_desktop_env=$(awk -F': ' '/^desktop_environment:/{gsub(/[[:space:]"'"'"']/, "", $2); sub(/#.*$/, "", $2); print $2}' "$_cfg" 2>/dev/null)
# macOS bar and border toggles, and whether their source builds ran (macos-sketchybar, macos-borders)
_macos_cfg() { awk -F': ' -v k="$1" '$1 == k {gsub(/[[:space:]"'"'"']/, "", $2); sub(/#.*$/, "", $2); print $2}' "$_cfg" 2>/dev/null || true; }
_macos_bar_cfg=$(_macos_cfg desktop_macos_bar)
_macos_borders_cfg=$(_macos_cfg desktop_macos_borders)
_macos_widgets_cfg=$(_macos_cfg desktop_macos_widgets)
_install_binaries_cfg=$(_macos_cfg packages_install_binaries)
_macos_layout_cfg=$(_macos_cfg desktop_agent_layout_enabled)
unset -f _macos_cfg
# Role defaults (roles/repos_dnf, roles/notes) apply when config.yml does not override these.
_gcloud_min_version=$(awk -F': ' '/^repos_dnf_gcloud_min_version:/{gsub(/[[:space:]"'"'"']/, "", $2); sub(/#.*$/, "", $2); print $2}' "$_cfg" 2>/dev/null)
[[ "$_gcloud_min_version" =~ ^[0-9]+(\.[0-9]+)*$ ]] || _gcloud_min_version="500.0.0"
_notes_repo_name=$(awk -F': ' '/^notes_repo_name:/{gsub(/[[:space:]"'"'"']/, "", $2); sub(/#.*$/, "", $2); print $2}' "$_cfg" 2>/dev/null)
# Plain directory name only (no path separators or leading dot-dot) since it is used in $HOME paths
[[ "$_notes_repo_name" =~ ^[A-Za-z0-9_][A-Za-z0-9._-]*$ ]] || _notes_repo_name="notes"
[[ -n "${HOME:-}" ]] || { echo "Error: HOME is not set" >&2; exit 2; }
_notes_dir="$HOME/$_notes_repo_name"
USER="${USER:-$(id -un)}"  # cron/env -i runs leave USER unset; later checks use it under set -u
# Read before _cfg goes away: the work Codex home (value up to an inline comment, quotes and spaces trimmed) and the
# user-updater opt-out.
_codex_work=$(awk '/^codex_work_config_dir:/ {sub(/^[^:]*:[[:space:]]*/, ""); sub(/[[:space:]]*#.*$/, "");
  sub(/[[:space:]]+$/, ""); gsub(/^["\047]|["\047]$/, ""); print; exit}' "$_cfg" 2>/dev/null || true)
_acli_site=$(awk '/^acli_site:/ {sub(/^[^:]*:[[:space:]]*/, ""); sub(/[[:space:]]*#.*$/, "");
  sub(/[[:space:]]+$/, ""); gsub(/^["\047]|["\047]$/, ""); print; exit}' "$_cfg" 2>/dev/null || true)
# Not in config.yml: the claude role's default (roles/claude/defaults/main.yml acli_site), Red Hat's site on the work
# profile and none on personal. Only an explicit acli_site: '' turns the check off.
if ! grep -q '^acli_site:' "$_cfg" 2>/dev/null; then
  if [[ "$profile" == "work" ]]; then _acli_site=redhat.atlassian.net; else _acli_site=""; fi
fi
_konflux_api_url=$(_cfg_value dotfiles_konflux_api_url)
# Personal agent homes for agent-cli-logins: config.yml overrides, defaults otherwise ("~" expanded there)
_claude_home=$(_cfg_value claude_default_config_dir)
_claude_home2=$(_cfg_value claude_personal2_config_dir)
_codex_personal=$(_cfg_value codex_personal_config_dir)
# Whether config.yml's rollout_enable ('all' or absent, or a list) enables a chunk.
_chunk_enabled() {
  grep -q '^rollout_enable:' "$_cfg" 2>/dev/null || return 0
  case $'\n'"$(_cfg_list rollout_enable)"$'\n' in *$'\n'all$'\n'* | *$'\n'"$1"$'\n'*) return 0 ;; esac
  return 1
}
_chrome_chunk_on=true
_chunk_enabled chrome || _chrome_chunk_on=false  # Chrome checks (desktop role)
# Tailscale operator the packages role manages: the login user unless config.yml sets packages_tailscale_operator
_ts_want=${SUDO_USER:-$USER}
grep -q '^packages_tailscale_operator:' "$_cfg" 2>/dev/null && _ts_want=$(_cfg_value packages_tailscale_operator)
_claude_home2_off=false
grep -qiE '^claude_personal2_instance_enabled:[[:space:]]*["'"'"']?(false|no|off|n|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null \
  && _claude_home2_off=true
_user_updates_off=false
grep -qiE '^packages_user_updates_enabled:[[:space:]]*["'"'"']?(false|no|off|0)["'"'"']?([[:space:]]|$)' "$_cfg" 2>/dev/null && _user_updates_off=true
# claude_extra_config_dirs, drive_sync_accounts and drive_sync_readonly_accounts (docs/drive-sync.md): one entry per line
_claude_extra_dirs=$(_cfg_list claude_extra_config_dirs)
_drive_accounts=$(_cfg_list drive_sync_accounts)
_drive_ro_accounts=$(_cfg_list drive_sync_readonly_accounts)
# the rclone config the Drive role writes (drive_sync_config, a path inside the home; the role default otherwise)
_drive_conf=$(_cfg_value drive_sync_config)
# shellcheck disable=SC2088  # a literal "~/" prefix from config.yml, expanded by hand
case "$_drive_conf" in
  "~/"*) _drive_conf="$HOME/${_drive_conf#\~/}" ;;
  /*) ;;
  *) _drive_conf="$HOME/.config/rclone/drive-sync.conf" ;;
esac
_getty_pairs=$(_cfg_list agent_getty_pairs)  # the pairs the agent-getty check wants running
_fqin_override=$(_cfg_yes_no containers_enforce_fqin_override no)
# Read here for checks further down: the distrobox name, umask, console keymap, LLMNR and mDNS settings
_dbx_name=$(_cfg_value container_name)
_system_umask=$(_cfg_value system_umask)
_system_keymap=$(_cfg_value system_keymap)
# (role default 'no'; 98-llmnr.conf has them in lowercase)
# The personal2 accounts (personal2-homes): role defaults follow profile; codex_enabled and antigravity_enabled skip a role
_p2_default=no; [[ "$profile" != personal ]] || _p2_default=yes
_agy_personal2=$(_cfg_yes_no antigravity_personal2_enabled "$_p2_default")
_codex_personal2=$(_cfg_yes_no codex_personal2_enabled "$_p2_default")
_agy_role=$(_cfg_yes_no antigravity_enabled yes)
_codex_role=$(_cfg_yes_no codex_enabled yes)
unset _p2_default
_agent_sync=$(_cfg_yes_no agent_config_sync_enabled yes)
_auto_apply=$(_cfg_yes_no auto_apply_enabled no)
_swarm_on=$(_cfg_yes_no agent_swarm_enabled "$(_cfg_yes_no agent_fleet_enabled no)") # agent_fleet_enabled: the old name
_swarm_ensure_on=$(_cfg_yes_no agent_swarm_ensure_enabled no)
_cron_on=$(_cfg_yes_no delegate_cron_enabled no)
_swarm_gh_on=$(_cfg_yes_no swarm_gh_token_enabled "$([[ "$profile" == work ]] && echo yes || echo no)") # work on, personal off
_browser_cli=$(_cfg_yes_no agents_browser_cli_enabled yes)
_browser_cli_dl=$(_cfg_yes_no packages_install_binaries yes)
_bc_home1=${_claude_home:-$HOME/.claude} _bc_home2=${_claude_home2:-$HOME/.claude-per2} _bc_home2_off=$_claude_home2_off
# The agents' Chrome profile (agents-chrome-profile): role defaults Agents, personal context on profile personal machines
_bc_agents_name=$(_cfg_value agents_chrome_profile_name)
_bc_agents_context=$(_cfg_value agents_chrome_context)
[[ -n "$_bc_agents_context" ]] || { [[ "$profile" == personal ]] && _bc_agents_context=personal || _bc_agents_context=work; }
_bc_agents_domains=$(_cfg_list agents_chrome_work_domains)
if [[ "$(uname -s)" == Darwin ]]; then _bc_chrome="/Applications/Google Chrome.app"; else _bc_chrome=/opt/google/chrome/chrome; fi
_llmnr_exp=$(_cfg_yes_no system_resolved_llmnr no)
_mdns_exp=$(_cfg_yes_no system_resolved_multicast_dns no)
[[ "$_llmnr_exp" =~ ^(no|yes|resolve)$ ]] || _llmnr_exp=no
[[ "$_mdns_exp" =~ ^(no|yes|resolve)$ ]] || _mdns_exp=no
# faillock thresholds the PAM checks expect: config.yml's, else group_vars' (5 and 900)
_flk_deny=$(_cfg_value system_faillock_deny); [[ "$_flk_deny" =~ ^[0-9]+$ ]] || _flk_deny=5
_flk_unlock=$(_cfg_value system_faillock_unlock_time); [[ "$_flk_unlock" =~ ^[0-9]+$ ]] || _flk_unlock=900
unset -f _cfg_read _cfg_value _cfg_list _cfg_yes_no _chunk_enabled
unset _cfg
[[ -z "$_cfg_tmp" ]] || { rm -f "$_cfg_tmp"; trap - EXIT; }  # the cleaned copy of config.yml
unset _cfg_tmp
# The personal2 home is another person's account: off on any machine that is not profile: personal (its role default
# follows profile, and pre_flight_checks refuses turning it on elsewhere).
[[ "$profile" == personal ]] || _claude_home2_off=true
# The Claude homes the claude role manages (a leftover personal2 home it no longer manages is not checked as one)
_claude_dirs=("$HOME/.claude" "$HOME/.claude-work")
$_claude_home2_off || _claude_dirs+=("$HOME/.claude-per2")
# Check tools as the login shell finds them: make verify runs with make's PATH, which lacks the user bin
# directories the dotfiles PATH puts first (the claude, codex and agy CLIs live there).
# Never as root (sudo may keep the user's HOME), and only directories this user owns that group and others
# cannot write, so a planted binary cannot shadow the tools the checks run.
if [[ $EUID -ne 0 ]]; then
  for _user_bin in "$HOME/.npm-global/bin" "$HOME/.local/bin"; do
    [[ -d "$_user_bin" && ! -L "$_user_bin" && -O "$_user_bin" && ":$PATH:" != *":$_user_bin:"* ]] || continue
    _user_bin_mode=$(ls -ld "$_user_bin")  # drwxr-xr-x...: group write at 5, other write at 8
    [[ "${_user_bin_mode:5:1}" != w && "${_user_bin_mode:8:1}" != w ]] && PATH="$_user_bin:$PATH"
  done
  unset _user_bin _user_bin_mode
fi

exec_cmd() { # execute locally or inside container
  if [[ -n "$CONTAINER" ]]; then
    if command -v distrobox &>/dev/null; then
      distrobox enter "$CONTAINER" -- "$@" 2>/dev/null
    elif command -v toolbox &>/dev/null; then
      toolbox run -c "$CONTAINER" "$@" 2>/dev/null
    else
      echo "Neither distrobox nor toolbox found" >&2; return 1
    fi
  else
    "$@" 2>/dev/null
  fi
}

# sysctl lives in /usr/sbin, which a non-root PATH lacks on Debian.
_sysctl() { PATH="$PATH:/usr/sbin:/sbin" sysctl "$@"; }

_sysctl_check() {
  local k="$1" v="$2" n="$3"; local got
  got=$(_sysctl -n "$k" 2>/dev/null || echo "?")
  if [[ "$got" == "$v" ]]; then record "$n" "PASS"
  elif [[ "$got" == "?" && "$EUID" -ne 0 ]]; then
    record "$n" "WARN" "$k unreadable as non-root (re-run with sudo to verify value=$v)"
  elif ${_csb_non_fedora:-false}; then record "$n" "WARN" "$k=$got expected $v (RHEL CSB — IT manages sysctl)"
  else record "$n" "FAIL" "$k=$got expected $v"; fi
}

# ---- User-level checks ----
if ! $SYSTEM_ONLY; then

# SSH auth to GitHub (bypass exec_cmd() — host SSH keys and agent are not forwarded into the container; exec_cmd() would use container key material and always fail)
_ssh_ret=0
_timeout_bin=$(command -v timeout || command -v gtimeout || true)
if [[ -n "$ONLY" && "$ONLY" != *",github-ssh-auth,"* ]]; then
  :  # not selected: skip the probe, it can wait for a security-key touch
elif [[ -z "$_timeout_bin" ]]; then
  record "github-ssh-auth" "WARN" "timeout not available (install gnu-coreutils on macOS) — skipping GitHub SSH auth check"
else
  # Read-only: never write known_hosts, never prompt. -v tells "key not on GitHub" from "key accepted, but BatchMode
  # cannot enter the FIDO2 PIN of a verify-required key (make ssh-keys)": the server answers the key query before signing.
  _ssh_err=$("$_timeout_bin" 10 ssh -v -T -o StrictHostKeyChecking=yes -o UserKnownHostsFile="$HOME/.ssh/known_hosts" \
    -o BatchMode=yes git@github.com 2>&1 >/dev/null) || _ssh_ret=$?
  if [[ "$_ssh_ret" -eq 1 ]]; then
    record "github-ssh-auth" "PASS" "exit 1 = GitHub auth success"
  elif [[ "$_ssh_ret" -eq 124 ]]; then
    record "github-ssh-auth" "WARN" "ssh timed out after 10s — network slow or github.com unreachable; auth status unknown"
  elif printf '%s\n' "$_ssh_err" | grep -q 'Server accepts key'; then
    record "github-ssh-auth" "PASS" "GitHub accepts the key; signing needs the PIN and a touch, so confirm with: ssh -T git@github.com"
  elif printf '%s\n' "$_ssh_err" | grep -q 'Offering public key'; then
    record "github-ssh-auth" "WARN" "GitHub rejected every offered key: make github-ssh-keys"
  else
    record "github-ssh-auth" "WARN" "ssh auth unconfirmed (exit $_ssh_ret)"
  fi
fi
unset _ssh_ret _ssh_err

# Active non-console SSH session check (PAM handle constraint)
# pam_handle_t is allocated at pam_start() and held for the session lifetime. Any SSH session
# open before provisioning began retains the pre-hardening PAM stack (old faillock thresholds,
# prior authselect profile, permissive pwquality). Warn so the operator closes those sessions
# and logs in fresh under the new PAM stack. macOS: 'who' output differs; skip there.
if $IS_LINUX && command -v who &>/dev/null; then
  # Only a session that began before the newest change to the PAM files counts: one that began after it already runs
  # the new stack. who prints the start as "YYYY-MM-DD HH:MM" (a C locale: "Mon DD HH:MM", no year); one that cannot be
  # read or dated, or that reads as in the future (a December session seen in January), still counts.
  _pam_mtime=$(stat -L -c %Y /etc/pam.d/system-auth /etc/pam.d/password-auth /etc/pam.d/sshd /etc/pam.d/sudo \
    /etc/security/faillock.conf /etc/security/pwquality.conf /etc/security/pwquality.conf.d/* 2>/dev/null | sort -n | tail -n 1) || true
  [[ "$_pam_mtime" =~ ^[0-9]+$ ]] || _pam_mtime=''
  _pts_sessions=0
  _pts_now=$(date +%s)
  while read -r _pts_day _pts_time; do
    _pts_start=$(date -d "$_pts_day $_pts_time" +%s 2>/dev/null) || _pts_start=''
    [[ -n "$_pam_mtime" && "$_pts_start" =~ ^[0-9]+$ ]] && (( _pts_start > _pam_mtime && _pts_start <= _pts_now )) && continue
    _pts_sessions=$((_pts_sessions + 1))
  done < <(who 2>/dev/null | awk '$2 ~ /^pts\// && $NF ~ /^\([^:]/ && $NF !~ /^\(tmux/ {print $3, $4}')
  if [[ "$_pts_sessions" -gt 0 ]]; then
    record "pam-session-continuity" "WARN" \
      "${_pts_sessions} active SSH session(s) (pts) predate this provisioning run and retain the old PAM stack — log out and reconnect to activate new faillock/pwquality/authselect settings"
  else
    record "pam-session-continuity" "PASS"
  fi
  unset _pts_sessions _pts_day _pts_time _pts_start _pts_now _pam_mtime
fi

# Dev tool presence
# In a Molecule CI container (MOLECULE_PROJECT_DIRECTORY set), many tools are intentionally
# absent (binary downloads skipped via packages_install_binaries: false, claude_install_method:
# skip, platform-only packages like bpfman/strace/gh absent on apt).  Demote to WARN so the
# smoke run exits 0 and the assert in verify-smoke.yml passes.
_tool_absent="FAIL"
[[ -n "${MOLECULE_PROJECT_DIRECTORY:-}" ]] && _tool_absent="WARN"
_tools=("kubectl:kubectl version --client" "podman:$($IS_LINUX && echo 'podman info' || echo 'podman --version')" "claude:claude --version" "gh:gh --version" "jq:jq --version" "tmux:tmux -V" "rg:rg --version" "fzf:fzf --version" "transcrypt:transcrypt --version" "gitleaks:gitleaks version" "direnv:direnv --version")
if [[ "$profile" == "work" ]]; then _tools+=("kind:kind version" "helm:helm version" "kustomize:kustomize version" "go:go version" "k9s:k9s version" "sops:sops --disable-version-check --version" "oras:oras version"); fi
# gitlint, both profiles: Fedora (dnf), Debian (apt) and macOS (brew); not in EPEL, so not on RHEL/Rocky.
if ! grep -qE '^ID="?(rhel|rocky|almalinux|centos)' /etc/os-release 2>/dev/null; then
  _tools+=("gitlint:gitlint --version")
fi
# Release-management tools installed on Linux work machines only (skopeo from dnf/apt, ec pinned). acli on every
# profile where the packages role installs it: Fedora x86_64 (not RHEL CSB, which IT owns) and macOS.
if [[ "$profile" == "work" && "$(uname -s)" == Linux ]]; then _tools+=("skopeo:skopeo --version" "ec:ec version"); fi
if { [[ "$(uname -m)" == x86_64 ]] && grep -q '^ID=fedora' /etc/os-release 2>/dev/null; } || [[ "$(uname -s)" == Darwin ]]; then
  _tools+=("acli:acli --version")
fi
for tool in "${_tools[@]}"; do
  name="${tool%%:*}"; cmd="${tool#*:}"
  # acli blocks on the session bus while the login keyring is locked, even for --version: keep the bus out of
  # its reach (in a subshell, so no other tool is affected).
  # shellcheck disable=SC2086  # intentional word-split: cmd is "binary arg1 arg2"
  if ( [[ "$name" == acli ]] && export DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent; exec_cmd $cmd &>/dev/null ); then record "$name" "PASS"
  # Hybrid tier: the dev container does not carry every host tool (helm, sops, ...).
  elif [[ -n "$CONTAINER" ]] && command -v "${cmd%% *}" &>/dev/null; then record "$name" "SKIP" "host-only CLI"
  else record "$name" "$_tool_absent" "not found"; fi
done
if [[ "$profile" == "work" ]] && $IS_LINUX && [[ "$(uname -m)" == x86_64 ]]; then
  if [[ -x "$HOME/.krew/bin/kubectl-krew" ]]; then
    if exec_cmd "$HOME/.krew/bin/kubectl-krew" version &>/dev/null; then record "krew" "PASS"
    else record "krew" "FAIL" "krew installed but version failed"; fi
  else record "krew" "$_tool_absent" "not found"; fi
fi
if ! $_codex_enabled; then
  record "codex" "PASS" "codex install disabled in config"
elif [[ -n "$CONTAINER" ]]; then
  record "codex" "SKIP" "host-only CLI"
elif exec_cmd codex --version &>/dev/null; then
  record "codex" "PASS"
else
  record "codex" "$_tool_absent" "not found — run: make codex"
fi
if ! $_grok_enabled; then
  record "grok" "PASS" "grok install disabled in config"
elif [[ -n "$CONTAINER" ]]; then
  record "grok" "SKIP" "host-only CLI"
elif exec_cmd "$HOME/.local/bin/grok" --version &>/dev/null; then
  record "grok" "PASS"
else
  record "grok" "$_tool_absent" "not found — run: make apply CHUNK=agents"
fi
# Work Codex login (work profile): delegate's codex:work target and owork need it; the codex role logs it in from
# vault_codex_api_key. `codex login status` prints only the method (a key masked), never the credential.
if [[ "$profile" != "work" ]] || ! $_codex_enabled; then
  record "codex-work-login" "PASS" "not applicable (personal profile or Codex disabled)"
else
  _codex_work=${_codex_work:-$HOME/.codex}; _codex_work=${_codex_work/#\~/$HOME}
  if [[ -n "$CONTAINER" ]]; then
    record "codex-work-login" "SKIP" "host-only"
  elif ! command -v codex &>/dev/null; then
    record "codex-work-login" "SKIP" "codex not installed"
  elif CODEX_HOME="$_codex_work" codex login status &>/dev/null; then
    record "codex-work-login" "PASS"
  else
    record "codex-work-login" "FAIL" "work Codex ($_codex_work) is not logged in: add vault_codex_api_key (make vault-edit), then make codex"
  fi
  unset _codex_work
fi
# Konflux login (work profile): the browser login is an owner step; only query the current session here.
if [[ -n "$CONTAINER" ]]; then
  record "konflux-login" "SKIP" "host-only"
elif [[ "$profile" != "work" || -z "$_konflux_api_url" ]]; then
  record "konflux-login" "PASS" "not applicable (personal profile or dotfiles_konflux_api_url unset)"
elif ! command -v oc &>/dev/null; then
  record "konflux-login" "SKIP" "oc not installed"
else
  # --show-server only reads the kubeconfig; whoami asks the server, so an expired token counts as logged out
  _konflux_server=$(${_timeout_bin:+"$_timeout_bin" 10} oc whoami --show-server </dev/null 2>/dev/null) || _konflux_server=
  if [[ -n "$_konflux_server" && "${_konflux_server%/}" != "${_konflux_api_url%/}" ]]; then
    record "konflux-login" "WARN" "current oc context is $_konflux_server, not Konflux ($_konflux_api_url): run konflux-login"
  elif [[ -n "$_konflux_server" ]] && \
      ${_timeout_bin:+"$_timeout_bin" 10} oc whoami --request-timeout=5s </dev/null &>/dev/null; then
    record "konflux-login" "PASS"
  else
    record "konflux-login" "WARN" "not logged in to Konflux ($_konflux_api_url): run konflux-login"
  fi
  unset _konflux_server
fi
unset _konflux_api_url
# Jira through acli (wherever acli_site is set: by default on the work profile only): the claude role logs it in from
# vault_acli_api_token. `acli jira auth status` shows the site and account, never the token.
if [[ -z "$_acli_site" ]]; then
  record "acli-auth" "PASS" "not applicable (acli_site unset: the personal profile's default)"
elif [[ -n "$CONTAINER" ]]; then
  record "acli-auth" "SKIP" "host-only"
else
  # ~/.local/bin: where the packages role puts acli on macOS.
  _acli_bin=$(command -v acli || { [[ -x "$HOME/.local/bin/acli" ]] && echo "$HOME/.local/bin/acli"; } || true)
  _acli_out=""
  # Like the claude role: acli reads its token from the login keyring, locked in an SSH-only session, where status
  # would fail and the WARN below would point at the wrong fix. Only a definite "locked" skips; an unknown probe
  # result (no busctl or security, a timeout) falls through to the status call.
  _acli_locked=false
  if [[ -n "$_acli_bin" && -f "$HOME/.config/laptop-setup/acli-token-configured" ]]; then
    if $IS_LINUX; then
      # GetAll, not Get: a new connection's first Get can abort gnome-keyring 50 (docs/logins.md).
      [[ $(${_timeout_bin:+"$_timeout_bin" 10} busctl --user call org.freedesktop.secrets \
        /org/freedesktop/secrets/collection/login org.freedesktop.DBus.Properties GetAll s \
        org.freedesktop.Secret.Collection 2>/dev/null) != *'"Locked" b true'* ]] \
        || _acli_locked=true
    else
      _acli_rc=0
      ${_timeout_bin:+"$_timeout_bin" 10} security show-keychain-info >/dev/null 2>&1 || _acli_rc=$?
      # 124: timed out; 126/127: security did not run. Anything else non-zero is a locked Keychain (152 over SSH).
      [[ $_acli_rc == 0 || $_acli_rc == 124 || $_acli_rc == 126 || $_acli_rc == 127 ]] || _acli_locked=true
      unset _acli_rc
    fi
  fi
  if $_acli_locked; then
    record "acli-auth" "SKIP" "login keyring locked (SSH session?): run make verify or make smoke-test from the desktop session"
  elif [[ -n "$_acli_bin" ]] && _acli_out=$(${_timeout_bin:+"$_timeout_bin" 20} "$_acli_bin" jira auth status 2>/dev/null) \
     && grep -qF "$_acli_site" <<<"$_acli_out"; then
    record "acli-auth" "PASS"
  elif [[ ! -f "$HOME/.config/laptop-setup/acli-token-configured" ]]; then
    # The claude role writes this marker (no secret) whenever the vault holds a token: without it this machine never
    # had one, so a work machine without Jira (or without acli) does not fail make verify.
    record "acli-auth" "PASS" "not applicable (no token in the vault: make acli-token to add one)"
  elif [[ -z "$_acli_bin" ]]; then
    record "acli-auth" "WARN" "the vault holds an acli token but acli is not installed: make packages"
  else
    record "acli-auth" "WARN" "acli (jira) is not logged in to the configured Jira site: make acli-token from a desktop session (expired tokens too; no Jira here: acli_site: '' in config.yml)"
  fi
  unset _acli_out _acli_bin _acli_locked
fi
unset _acli_site

# Positively a container (a --container run, the container runtime's marker files, or systemd-detect-virt): used by the Drive
# checks and the dev-container checks below.
_in_container=false
if [[ -n "$CONTAINER" || -f /run/.containerenv || -f /.dockerenv ]] ||
   { $IS_LINUX && command -v systemd-detect-virt &>/dev/null && systemd-detect-virt --container --quiet; }; then
  _in_container=true
fi

# Drive sync (docs/drive-sync.md): a token per account (only its presence is read) and a push job that has not failed:
# the systemd user unit on Linux, the LaunchAgent's last exit status on macOS.
_drive_label=com.laptop-setup.drive-sync-push
[[ -n "${_drive_conf:-}" ]] || _drive_conf="$HOME/.config/rclone/drive-sync.conf"
# What the rclone config says about one section, read the way rclone reads it (blanks around lines and inside the brackets do
# not matter; a key and its value are split at the first = or :, so "scope: drive" is a scope line; comments are skipped;
# keys are compared in lower case): "<sections> <scope lines> <scope lines other than drive.readonly> <token lines> <type =
# drive lines> <other type lines> <lines of any other key>". Only type, client_id, client_secret, scope, token and team_drive
# may appear in a section: another key (env_auth, service_account_file, token_url ...) can change which credentials rclone
# uses. Values are never printed. No config file is "0 0 0 0 0 0 0"; a config that exists but cannot be read is "-1 -1 -1 -1 -1
# -1 -1", which every caller treats as a failure (never as "nothing there").
_drive_section() {
  local out
  [[ -e "$_drive_conf" || -L "$_drive_conf" ]] || { echo "0 0 0 0 0 0 0"; return 0; }
  out=$(DRIVE_SECTION=$1 awk '
    BEGIN { s = ENVIRON["DRIVE_SECTION"] }
    { l = $0; sub(/^[[:space:]]+/, "", l); sub(/[[:space:]]+$/, "", l) }
    l ~ /^\[.*\]$/ { h = l; sub(/^\[[[:space:]]*/, "", h); sub(/[[:space:]]*\]$/, "", h); f = (h == s); if (f) n++; next }
    !f || l == "" || l ~ /^[#;]/ { next }
    { p = match(l, /[=:]/); if (!p) next
      k = tolower(substr(l, 1, p - 1)); v = substr(l, p + 1)
      sub(/[[:space:]]+$/, "", k); sub(/^[[:space:]]+/, "", v)
      if (k == "scope") { sc++; if (v != "drive.readonly") bad++ }
      else if (k == "token") tk++
      else if (k == "type") { if (v == "drive") ty++; else tyo++ }
      else if (k != "client_id" && k != "client_secret" && k != "team_drive") oth++ }
    END { print n + 0, sc + 0, bad + 0, tk + 0, ty + 0, tyo + 0, oth + 0 }' "$_drive_conf" 2>/dev/null) || out=""
  echo "${out:--1 -1 -1 -1 -1 -1 -1}"
}
# Exactly one token line, like drive-pull (a duplicated token line is not a token anybody enrolled).
_drive_has_token() { local n _sc _bad tk; read -r n _sc _bad tk _ <<<"$(_drive_section "$1")"; [[ ${tk:--1} -eq 1 ]]; }
# The hash of the refresh token of one section (the value goes into sha256 and is never printed; a token with no refresh_token
# field is hashed whole): what the marker holds. Not the whole line: rclone rewrites the access token there on every refresh.
# No hash (non-zero) when the line names "refresh_token" more than once or the value has a backslash, as in drive-pull.
_drive_token_hash() {
  local v
  v=$(DRIVE_SECTION=$1 awk '
    BEGIN { s = ENVIRON["DRIVE_SECTION"] }
    { l = $0; sub(/^[[:space:]]+/, "", l); sub(/[[:space:]]+$/, "", l) }
    l ~ /^\[.*\]$/ { h = l; sub(/^\[[[:space:]]*/, "", h); sub(/[[:space:]]*\]$/, "", h); f = (h == s); next }
    !f || l == "" || l ~ /^[#;]/ { next }
    { p = match(l, /[=:]/); if (!p) next
      k = tolower(substr(l, 1, p - 1)); v = substr(l, p + 1)
      sub(/[[:space:]]+$/, "", k); sub(/^[[:space:]]+/, "", v)
      if (k == "token") { t = v; if (gsub(/"refresh_token"/, "&", t) > 1) bad = 1
        if (match(v, /"refresh_token"[[:space:]]*:[[:space:]]*"[^"]*"/)) { v = substr(v, RSTART, RLENGTH); gsub(/[[:space:]]+/, "", v); if (v ~ /\\/) bad = 1 }
        print v } }
    END { if (bad) exit 1 }' "$_drive_conf" 2>/dev/null) || return 1  # a failed read is no hash, never the hash of nothing
  printf '%s\n' "$v" | { if command -v sha256sum >/dev/null; then sha256sum; else shasum -a 256; fi; } | cut -d ' ' -f 1
}
# A read-only remote is usable when it holds exactly one token and drive-pull auth enrolled that very token on this machine (its
# marker names the hash of the token it got from a consent that ran here): a token that was already there, or pasted or swapped
# after the consent, has an unknown origin and scope, and drive-pull refuses it.
_drive_ro_enrolled() {
  local tag hash cur _
  _drive_has_token "drive-$1-ro" || return 1
  [[ -f "$HOME/.local/state/drive-pull/$1.enrolled" ]] || return 1
  read -r tag hash _ <"$HOME/.local/state/drive-pull/$1.enrolled" || true
  cur=$(_drive_token_hash "drive-$1-ro") || return 1
  [[ $tag == token-sha256 && -n ${hash:-} && $hash == "$cur" ]]
}
# Every drive-* section of the config that is not one of the configured read-only remotes (the names are in $1, one per line):
# a write remote or an unconfigured -ro one, with or without a token, is a write credential or a stale one on a work machine.
# Prints -1 when a config that exists cannot be read (a failure for the caller), 0 when there is none.
_drive_foreign_sections() {
  local out
  [[ -e "$_drive_conf" || -L "$_drive_conf" ]] || { echo 0; return 0; }
  out=$(DRIVE_KEEP=$(while read -r _k; do [[ -z "$_k" ]] || echo "drive-$_k-ro"; done <<<"$1") awk '
    BEGIN { n = split(ENVIRON["DRIVE_KEEP"], k, "\n"); for (i = 1; i <= n; i++) ok[k[i]] = 1 }
    { l = $0; sub(/^[[:space:]]+/, "", l); sub(/[[:space:]]+$/, "", l) }
    l ~ /^\[[[:space:]]*drive-/ { h = l; sub(/^\[[[:space:]]*/, "", h); sub(/[[:space:]]*\].*$/, "", h); if (!(h in ok)) c++ }
    END { print c + 0 }' "$_drive_conf" 2>/dev/null) || out=""
  echo "${out:--1}"
}
# Is a push job loaded or running right now (not just enabled or present as a file)? The units, and the LaunchAgent in either
# launchd domain. Only an explicit "not there" answer counts as no: systemctl is-active must say inactive or failed (a unit that
# does not exist is inactive), launchctl print must say "Could not find ..." with rc 112 or 113. Activating, active, reloading, an empty
# answer or any other error is a job (or a state nobody can vouch for), so returns 0 and the caller fails. One exception: inside
# a positively detected container (CI's Molecule containers) systemctl --user often has no manager to ask and answers nothing at
# all; with no user manager nothing is loaded, so an empty answer there counts as inactive (any other answer still counts as a
# job, and on a real machine an empty answer still fails). Unit files left behind are caught by the checks that follow.
# The push job's plist: in our launchd directory, or where earlier applies put it (macOS)
_drive_plist() {
  [[ -e "$HOME/.local/share/laptop-setup/launchd/$_drive_label.plist" || -e "$HOME/Library/LaunchAgents/$_drive_label.plist" ]]
}
_drive_job_active() {
  local u st o
  if $IS_LINUX; then
    for u in drive-sync-push.timer drive-sync-push.service; do
      st=$(systemctl --user is-active "$u" 2>/dev/null) || true
      if [[ -z $st ]] && $_in_container; then continue; fi
      [[ $st == inactive || $st == failed ]] || return 0
    done
    return 1
  fi
  for u in "gui/$(id -u)" "user/$(id -u)"; do
    o=$(launchctl print "$u/$_drive_label" 2>&1) && return 0
    [[ $? == 11[23] && $o == *"Could not find"* ]] || return 0
  done
  return 1
}
# Read-only accounts (drive_sync_readonly_accounts, drive-pull): the same presence-only token check on the drive-<account>-ro remote.
_drive_ro_missing=""
if [[ -n "$_drive_ro_accounts" && -z "$CONTAINER" ]]; then
  while read -r _da; do
    [[ -n "$_da" ]] || continue
    _drive_ro_enrolled "$_da" || _drive_ro_missing+=" $_da"
  done <<<"$_drive_ro_accounts"
fi
_drive_foreign=0
_drive_work_bad=""
if [[ "$profile" == "work" && -z "$CONTAINER" ]]; then
  _drive_foreign=$(_drive_foreign_sections "$_drive_ro_accounts")
  if [[ "$_drive_foreign" -lt 0 ]]; then
    _drive_work_bad="$_drive_conf could not be read, so a write credential in it cannot be ruled out"
  elif [[ "$_drive_foreign" -ne 0 ]]; then
    _drive_work_bad="$_drive_foreign drive-* remote(s) in $_drive_conf besides the read-only ones (a write credential or a stale remote: delete the sections, revoke the client at Google Account > Security > Third-party access, make apply CHUNK=drive_sync)"
  fi
fi
if [[ "$profile" == "work" ]]; then
  # work machines never push personal Drive (owner decision 2026-12-02): the role refuses accounts and removes the job;
  # read-only pulling is allowed (owner decision 2026-12-16)
  if [[ -n "$_drive_work_bad" ]]; then record "drive-sync-auth" "FAIL" "$_drive_work_bad"
  elif [[ -z "$_drive_ro_accounts" ]]; then record "drive-sync-auth" "PASS" "not applicable (work machine)"
  elif [[ -n "$CONTAINER" ]]; then record "drive-sync-auth" "SKIP" "host only"
  elif [[ -n "$_drive_ro_missing" ]]; then
    record "drive-sync-auth" "WARN" "read-only not authorized on this machine:$_drive_ro_missing (drive-pull auth <account>)"
  else record "drive-sync-auth" "PASS"; fi
  if [[ -z "$CONTAINER" ]] && _drive_job_active; then
    record "drive-sync-push" "FAIL" "a personal Drive push job is loaded or running on a work machine, or its state could not be read (systemctl --user is-active / launchctl print gave no inactive or not-loaded answer): make apply CHUNK=drive_sync"
  elif $IS_LINUX && [[ -z "$CONTAINER" ]] && { [[ -e "$HOME/.config/systemd/user/drive-sync-push.timer" ]] || [[ -e "$HOME/.config/systemd/user/drive-sync-push.service" ]]; }; then
    # a deployed unit is a push job waiting for a manager: in a container (or a toolbox on a work host) the manager cannot be asked
    record "drive-sync-push" "FAIL" "a personal Drive push unit is deployed on a work machine (~/.config/systemd/user/drive-sync-push.timer or .service): make apply CHUNK=drive_sync"
  elif { $IS_LINUX && [[ -z "$CONTAINER" ]] && systemctl --user is-enabled --quiet drive-sync-push.timer 2>/dev/null; } ||
     _drive_plist || [[ -e "$HOME/.local/bin/drive-sync" ]]; then
    record "drive-sync-push" "WARN" "leftover personal Drive push on a work machine: make apply CHUNK=drive_sync"
  else record "drive-sync-push" "PASS" "not applicable (work machine)"; fi
elif [[ -z "$_drive_accounts" ]]; then
  if [[ -z "$_drive_ro_accounts" ]]; then record "drive-sync-auth" "PASS" "not applicable (no drive_sync_accounts)"
  elif [[ -n "$CONTAINER" ]]; then record "drive-sync-auth" "SKIP" "host only"
  elif [[ -n "$_drive_ro_missing" ]]; then
    record "drive-sync-auth" "WARN" "read-only not authorized on this machine:$_drive_ro_missing (drive-pull auth <account>)"
  else record "drive-sync-auth" "PASS"; fi
  if $IS_LINUX && [[ -z "$CONTAINER" ]] && systemctl --user is-enabled --quiet drive-sync-push.timer 2>/dev/null; then
    record "drive-sync-push" "WARN" "no drive_sync_accounts but drive-sync-push.timer is enabled: make apply CHUNK=drive_sync"
  elif ! $IS_LINUX && _drive_plist; then
    record "drive-sync-push" "WARN" "no drive_sync_accounts but the $_drive_label LaunchAgent is deployed: make apply CHUNK=drive_sync"
  else record "drive-sync-push" "PASS" "not applicable (no drive_sync_accounts)"; fi
elif [[ -n "$CONTAINER" ]]; then
  record "drive-sync-auth" "SKIP" "host only"
  record "drive-sync-push" "SKIP" "host only"
else
  _drive_missing=""
  while read -r _da; do
    [[ -n "$_da" ]] || continue
    _drive_has_token "drive-$_da" || _drive_missing+=" $_da"
  done <<<"$_drive_accounts"
  if [[ -z "$_drive_missing" && -z "$_drive_ro_missing" ]]; then record "drive-sync-auth" "PASS"
  else
    _drive_msg=""
    [[ -z "$_drive_missing" ]] || _drive_msg="not authorized on this machine:$_drive_missing (drive-sync auth <account>, or make vault-drive-token on a machine that is)"
    [[ -z "$_drive_ro_missing" ]] || _drive_msg="${_drive_msg:+$_drive_msg; }read-only not authorized on this machine:$_drive_ro_missing (drive-pull auth <account>)"
    record "drive-sync-auth" "WARN" "$_drive_msg"
    unset _drive_msg
  fi
  if $IS_LINUX; then
    if systemctl --user is-failed --quiet drive-sync-push.service 2>/dev/null; then
      record "drive-sync-push" "FAIL" "the last push failed: systemctl --user status drive-sync-push"
    elif ! systemctl --user is-enabled --quiet drive-sync-push.timer 2>/dev/null; then
      record "drive-sync-push" "WARN" "drive-sync-push.timer is not enabled (it needs rclone and the OAuth client in the vault, docs/drive-sync.md): make apply CHUNK=drive_sync"
    else record "drive-sync-push" "PASS"; fi
  else
    # the agent is in the GUI login domain, or the user domain when the role ran without a console login
    _drive_job=$(launchctl print "gui/$(id -u)/$_drive_label" 2>/dev/null) ||
      _drive_job=$(launchctl print "user/$(id -u)/$_drive_label" 2>/dev/null) || _drive_job=""
    # "last exit code = 1"; "(never exited)" before the first run
    _drive_rc=$(sed -n 's/^[[:space:]]*last exit code = \(-\{0,1\}[0-9][0-9]*\).*/\1/p' <<<"$_drive_job" | head -n 1)
    if [[ -z "$_drive_job" ]]; then
      record "drive-sync-push" "WARN" "the $_drive_label LaunchAgent is not loaded (it needs rclone and the OAuth client in the vault, docs/drive-sync.md): make apply CHUNK=drive_sync"
    elif [[ -n "$_drive_rc" && "$_drive_rc" != 0 ]]; then
      record "drive-sync-push" "FAIL" "the last push failed (exit $_drive_rc): ~/.local/state/log/drive-sync-push.log"
    else record "drive-sync-push" "PASS"; fi
    unset _drive_job _drive_rc
  fi
  unset _drive_missing _da
fi
# Pull-only Drive (drive_sync_readonly_accounts, docs/drive-sync.md): a work machine must hold no push job (loaded, enabled or as a
# file), no drive-sync command and no drive-* remote other than the configured read-only ones; every drive-<account>-ro section
# must exist once and be scoped drive.readonly and nothing else; the drive-pull command must be deployed while accounts are
# configured, and absent when none is; no account is both pushed and pulled.
_drive_overlap=""
while read -r _da; do
  [[ -n "$_da" ]] || continue
  while read -r _db; do
    [[ -n "$_db" ]] || continue
    if [[ "$_da" == "$_db" || "$_da-ro" == "$_db" ]]; then _drive_overlap+=" $_da"; fi
  done <<<"$_drive_accounts"
done <<<"$_drive_ro_accounts"
if [[ -z "$_drive_ro_accounts" ]]; then
  if [[ -n "$CONTAINER" ]]; then record "drive-pull-readonly" "PASS" "not applicable (no drive_sync_readonly_accounts)"
  elif [[ -e "$HOME/.local/bin/drive-pull" || -L "$HOME/.local/bin/drive-pull" ]]; then
    _drive_pull_state=WARN
    [[ "$profile" != "work" ]] || _drive_pull_state=FAIL
    # shellcheck disable=SC2088  # message text, not a path
    record "drive-pull-readonly" "$_drive_pull_state" "~/.local/bin/drive-pull is left over with no drive_sync_readonly_accounts: make apply CHUNK=drive_sync"
    unset _drive_pull_state
  elif [[ -n "$_drive_work_bad" ]]; then record "drive-pull-readonly" "FAIL" "$_drive_work_bad"
  else record "drive-pull-readonly" "PASS" "not applicable (no drive_sync_readonly_accounts)"; fi
elif [[ -n "$CONTAINER" ]]; then
  record "drive-pull-readonly" "SKIP" "host only"
else
  _drive_pull_bad=""
  _drive_pull_warn=""
  [[ -z "$_drive_overlap" ]] || _drive_pull_bad+=" account(s)$_drive_overlap in both drive_sync_accounts and drive_sync_readonly_accounts (one pushes, the other pulls: never both, and the -ro remote must not be a write account);"
  if [[ "$profile" == "work" ]]; then
    if _drive_job_active; then _drive_pull_bad+=" a push job is loaded or running on a work machine, or its state could not be read;"; fi
    if { $IS_LINUX && systemctl --user is-enabled --quiet drive-sync-push.timer 2>/dev/null; } ||
       { $IS_LINUX && [[ -e "$HOME/.config/systemd/user/drive-sync-push.timer" || -e "$HOME/.config/systemd/user/drive-sync-push.service" ]]; } ||
       _drive_plist; then
      _drive_pull_bad+=" a push job exists on a work machine;"
    fi
    if [[ -e "$HOME/.local/bin/drive-sync" ]]; then _drive_pull_bad+=" the drive-sync command exists on a work machine;"; fi
    # -1 means the config could not be read (the ro-account check below reports that); it is not a count
    if [[ "$_drive_foreign" -gt 0 ]]; then
      _drive_pull_bad+=" $_drive_foreign other drive-* remote(s) in $_drive_conf (a write credential or a stale remote);"
    fi
  fi
  while read -r _da; do
    [[ -n "$_da" ]] || continue
    read -r _dn _dsc _dbad _dtk _dty _dtyo _doth <<<"$(_drive_section "drive-$_da-ro")"
    if [[ "$_dn" -lt 0 ]]; then _drive_pull_bad+=" $_drive_conf could not be read;"
    elif [[ "$_dn" -eq 0 ]]; then _drive_pull_warn+=" drive-$_da-ro is not configured yet (make apply CHUNK=drive_sync);"
    elif [[ "$_dn" -gt 1 ]]; then _drive_pull_bad+=" drive-$_da-ro is in the config more than once;"
    elif [[ "$_dsc" -ne 1 || "$_dbad" -gt 0 || "$_dty" -ne 1 || "$_dtyo" -gt 0 || "$_dtk" -gt 1 || "$_doth" -gt 0 ]]; then
      _drive_pull_bad+=" drive-$_da-ro is not exactly one type = drive with one scope = drive.readonly, at most one token and no other setting;"
    fi
  done <<<"$_drive_ro_accounts"
  if [[ ! -x "$HOME/.local/bin/drive-pull" ]]; then _drive_pull_bad+=" ~/.local/bin/drive-pull is missing;"; fi
  if [[ -n "$_drive_pull_bad" ]]; then record "drive-pull-readonly" "FAIL" "${_drive_pull_bad# } make apply CHUNK=drive_sync"
  elif [[ -n "$_drive_pull_warn" ]]; then record "drive-pull-readonly" "WARN" "${_drive_pull_warn# }"
  else record "drive-pull-readonly" "PASS"; fi
  unset _drive_pull_bad _drive_pull_warn _dn _dsc _dbad _dtk _dty _dtyo _doth
fi
unset _drive_accounts _drive_ro_accounts _drive_ro_missing _drive_label _da _db _k _drive_conf _drive_foreign _drive_work_bad _drive_overlap
unset -f _drive_section _drive_has_token _drive_token_hash _drive_ro_enrolled _drive_foreign_sections _drive_job_active _drive_plist
# Agent CLI logins (personal Claude homes, extra Claude dirs, personal Codex): logging in is an interactive owner step, so WARN with the
# command and never start one. Each Claude home is checked as cper/cper2 run it: CLAUDE_CONFIG_DIR set to that home
# (on macOS the Keychain item depends on it) and the backend and token variables claude_personal clears unset, so an
# exported API key cannot pass for a login. The status commands print account details (discarded) and may refresh
# Claude's state files. The shared logins tool also covers cwork and agy; work Codex has codex-work-login.
# docs/logins.md lists their sign-in steps. Runs unless --only leaves it out (claude starts
# slowly). stdin is /dev/null so no CLI can wait for input; exit 124 (timeout) is reported apart from a logout.
_logged_out=() _timed_out=()
if [[ -n "$ONLY" && "$ONLY" != *",agent-cli-logins,"* ]]; then
  :  # not selected
elif [[ -n "$CONTAINER" ]]; then
  record "agent-cli-logins" "SKIP" "host-only"
else
  _to=()
  [[ -n "${_timeout_bin:-}" ]] && _to=("$_timeout_bin" 30)
  # Pasteable home for the hint: ~/ for paths under $HOME, shell-quoted otherwise
  _home_disp() { if [[ "$1" == "$HOME"/* ]]; then printf "%s/%q" "~" "${1#"$HOME"/}"; else printf '%q' "$1"; fi; }
  _cd=${_claude_home:-$HOME/.claude}; _claude_homes=("${_cd/#\~/$HOME}")
  _cd=${_claude_home2:-$HOME/.claude-per2}; $_claude_home2_off || _claude_homes+=("${_cd/#\~/$HOME}")
  # config.yml's claude_extra_config_dirs (~/.claude-<name>, as the play asserts), except cwork's Vertex home
  while IFS= read -r _cd; do
    [[ "$_cd" == "$HOME/.claude-"* && "${_cd#"$HOME/.claude-"}" =~ ^[a-z0-9][a-z0-9-]*$ && "$_cd" != "$HOME/.claude-work" \
       && " ${_claude_homes[*]} " != *" $_cd "* ]] && _claude_homes+=("$_cd")
  done <<<"${_claude_extra_dirs:-}"
  if command -v claude &>/dev/null; then
    for _cd in "${_claude_homes[@]}"; do
      [[ -d "$_cd" ]] || continue
      _rc=0
      env -u CLAUDE_CODE_USE_VERTEX -u ANTHROPIC_VERTEX_PROJECT_ID -u CLOUD_ML_REGION \
          -u GOOGLE_APPLICATION_CREDENTIALS -u GOOGLE_CLOUD_PROJECT -u ANTHROPIC_BASE_URL -u ANTHROPIC_API_KEY \
          -u ANTHROPIC_AUTH_TOKEN -u CLAUDE_CODE_OAUTH_TOKEN -u CLAUDE_CODE_USE_BEDROCK -u CLAUDE_CODE_USE_FOUNDRY \
          CLAUDE_CONFIG_DIR="$_cd" ${_to[@]+"${_to[@]}"} claude auth status &>/dev/null </dev/null || _rc=$?
      _disp=$(_home_disp "$_cd")
      if (( _rc == 124 )); then _timed_out+=("$_disp")
      elif (( _rc != 0 )); then _logged_out+=("CLAUDE_CONFIG_DIR=$_disp claude auth login")
      elif [[ "$_cd" == "$HOME/.claude" ]]; then
        # Tools that start claude without CLAUDE_CONFIG_DIR (launchd jobs, the desktop app, IDEs) read the default
        # login, which macOS keeps in another Keychain item than the one cper's CLAUDE_CONFIG_DIR=~/.claude uses
        # (Linux shares ~/.claude/.credentials.json, so both agree there). env runs the binary, not the zsh wrapper.
        _rc=0
        env -u CLAUDE_CONFIG_DIR -u CLAUDE_CODE_USE_VERTEX -u ANTHROPIC_VERTEX_PROJECT_ID -u CLOUD_ML_REGION \
            -u GOOGLE_APPLICATION_CREDENTIALS -u GOOGLE_CLOUD_PROJECT -u ANTHROPIC_BASE_URL -u ANTHROPIC_API_KEY \
            -u ANTHROPIC_AUTH_TOKEN -u CLAUDE_CODE_OAUTH_TOKEN -u CLAUDE_CODE_USE_BEDROCK -u CLAUDE_CODE_USE_FOUNDRY \
            ${_to[@]+"${_to[@]}"} claude auth status &>/dev/null </dev/null || _rc=$?
        if (( _rc == 124 )); then _timed_out+=("$_disp (CLAUDE_CONFIG_DIR unset)")
        elif (( _rc != 0 )); then _logged_out+=("env -u CLAUDE_CONFIG_DIR claude auth login"); fi
      fi
    done
  fi
  _cx=${_codex_personal:-$HOME/.codex-personal}; _cx=${_cx/#\~/$HOME}
  if $_codex_enabled && command -v codex &>/dev/null && [[ -d "$_cx" ]]; then
    _rc=0
    env -u OPENAI_API_KEY -u CODEX_API_KEY -u OPENAI_BASE_URL -u OPENAI_ORG_ID -u OPENAI_PROJECT_ID CODEX_HOME="$_cx" \
      ${_to[@]+"${_to[@]}"} codex login status &>/dev/null </dev/null || _rc=$?
    _disp=$(_home_disp "$_cx")
    if (( _rc == 124 )); then _timed_out+=("$_disp")
    elif (( _rc != 0 )); then _logged_out+=("CODEX_HOME=$_disp codex login"); fi
  fi
  _msg=""
  (( ${#_logged_out[@]} == 0 )) || _msg="not logged in, run: $(printf '%s; ' "${_logged_out[@]}")"
  (( ${#_timed_out[@]} == 0 )) || _msg="${_msg}login status timed out for: $(printf '%s; ' "${_timed_out[@]}")"
  if [[ -z "$_msg" ]]; then record "agent-cli-logins" "PASS"
  else record "agent-cli-logins" "WARN" "${_msg%; }"; fi
  unset _to _msg _cd _cx _disp _rc _claude_homes
  unset -f _home_disp
fi
unset _logged_out _timed_out _codex_personal
# Shared login catalog: one host-only check; the tool owns all probes and never starts a sign-in.
if $SYSTEM_ONLY || [[ -n "$ONLY" && "$ONLY" != *",logins,"* ]]; then
  :  # not selected
elif [[ -n "$CONTAINER" ]]; then
  record "logins" "SKIP" "host-only"
elif [[ ! -x "$HOME/.local/bin/logins" ]]; then
  record "logins" "WARN" "logins tool not installed: make dotfiles"
else
  _logins_out=$("$HOME/.local/bin/logins" --json </dev/null 2>/dev/null) || true
  if _logins_bad=$(printf '%s' "$_logins_out" | python3 -I -c '
import json, sys
try:
    value = json.load(sys.stdin)
    rows = value["logins"]
    assert isinstance(rows, list)
    assert all(row["state"] in ("ok", "missing", "expiring", "unknown", "n/a") for row in rows)
    print("; ".join(row["name"] + ": " + row["state"] + " (run: " + row["fix"] + ")"
                    for row in rows if row["state"] not in ("ok", "n/a")))
except (ValueError, KeyError, TypeError, AssertionError):
    sys.exit(1)
' 2>/dev/null); then
    if [[ -z "$_logins_bad" ]]; then record "logins" "PASS"
    else record "logins" "WARN" "$_logins_bad"; fi
  else
    record "logins" "WARN" "login status unavailable: make dotfiles, then logins"
  fi
  unset _logins_out _logins_bad
fi
# Machine facts for runtime tools (common role): delegate reads the profile to keep the personal2 accounts, another
# person's, to personal machines, and takes a missing file for a work machine.
if [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  _mj="$HOME/.local/share/laptop-setup/machine.json"
  if [[ ! -f "$_mj" ]]; then
    record "machine-facts" "WARN" "$_mj missing: make apply CHUNK=dotfiles (the common role writes it)"
  elif ! grep -qE "\"profile\":[[:space:]]*\"$profile\"" "$_mj"; then
    record "machine-facts" "WARN" "$_mj does not say profile $profile: re-run make apply CHUNK=dotfiles"
  elif ! grep -q '"work_dirs"' "$_mj" || grep -q '"work_delegation"' "$_mj"; then
    # delegate's work floor reads work_dirs: without it a work folder outside a work_orgs repo reads as the profile.
    # work_delegation is retired (work data never goes to personal accounts); a delegate before 0.17 still reads it.
    record "machine-facts" "WARN" "$_mj lacks work_dirs or still has work_delegation (written by an older apply): re-run make apply CHUNK=dotfiles"
  else record "machine-facts" "PASS"; fi
  # The personal2 accounts (cper2, oper2, gper2) are another person's. On a work machine none of their homes (nor the
  # .unused copies an earlier version suggested) or launchers may exist: the agents chunk deletes the homes, the
  # dotfiles chunk renders no launchers. On a personal machine each enabled one has its home.
  _p2_bad=() _p2_warn=()
  if [[ "$profile" != personal ]]; then
    _p2_left=()
    # shellcheck disable=SC2088  # paths to show, not to expand
    for _d in .claude-per2 .codex-personal2 .gemini-per2; do
      for _s in '' .unused; do [[ ! -e "$HOME/$_d$_s" && ! -L "$HOME/$_d$_s" ]] || _p2_left+=("~/$_d$_s"); done
    done
    (( ${#_p2_left[@]} == 0 )) || _p2_bad+=("${_p2_left[*]} present: make apply CHUNK=agents (deletes them; a home with user data needs personal2_remove_with_data: true in config.yml, after copying it elsewhere)")
    _p2_fn='^[[:space:]]*((function[[:space:]]+)?(cper2|oper2|gper2)[[:space:]]*\(|alias[[:space:]]+(cper2|oper2|gper2)=)'
    # shellcheck disable=SC2088  # paths to show, not to expand
    ! grep -qE "$_p2_fn" "$HOME/.zshrc" 2>/dev/null || _p2_bad+=("personal2 launchers in ~/.zshrc: make apply CHUNK=dotfiles")
    # shellcheck disable=SC2088
    ! grep -qE "$_p2_fn" "$HOME/.config/zsh/local.zsh" 2>/dev/null \
      || _p2_bad+=("personal2 launchers in ~/.config/zsh/local.zsh: remove them by hand")
    unset _p2_left _p2_fn _d _s
  else
    # home, whether this machine sets it up (role on and account on)
    _p2_on() { [[ "$1" == yes && "$2" == yes ]] && echo yes || echo no; }
    _p2_homes=(".claude-per2 $($_claude_home2_off && echo no || echo yes) claude_personal2_instance_enabled"
               ".codex-personal2 $(_p2_on "$_codex_role" "$_codex_personal2") codex_personal2_enabled")
    _p2_homes+=(".gemini-per2 $(_p2_on "$_agy_role" "$_agy_personal2") antigravity_personal2_enabled")
    for _h in "${_p2_homes[@]}"; do
      read -r _d _want _key <<<"$_h"
      # shellcheck disable=SC2088  # paths to show, not to expand
      if [[ "$_want" == yes && ! -d "$HOME/$_d" ]]; then _p2_warn+=("~/$_d missing: make apply CHUNK=agents")
      elif [[ "$_want" != yes && -d "$HOME/$_d" ]]; then
        # agy probes of a signed-out leftover home open sign-in tabs; tools that probe logins take it for an account
        _p2_warn+=("~/$_d is there but $_key is off (or its role is): make backup, then mv ~/$_d ~/$_d.unused, or turn it on")
      fi
    done
    unset -f _p2_on
    unset _p2_homes _h _d _want _key
  fi
  if (( ${#_p2_bad[@]} > 0 )); then
    _p2_msg=$(printf '%s; ' "${_p2_bad[@]}")
    record "personal2-homes" "FAIL" "profile: $profile machine (the personal2 accounts are another person's): ${_p2_msg%; }"
  elif (( ${#_p2_warn[@]} > 0 )); then
    _p2_msg=$(printf '%s; ' "${_p2_warn[@]}")
    record "personal2-homes" "WARN" "${_p2_msg%; }"
  else record "personal2-homes" "PASS"; fi
  unset _p2_bad _p2_warn _p2_msg
  unset _mj
fi
unset _agy_personal2 _codex_personal2 _agy_role _codex_role
# Daily user-space updater (packages role; docs/auto-updates.md): Linux host only
if $IS_LINUX && [[ -z "$CONTAINER" ]]; then
  if $_user_updates_off; then
    if [[ ! ("$EUID" -eq 0 && -n "${SUDO_USER:-}") ]] && systemctl --user is-enabled laptop-user-update.timer &>/dev/null; then
      record "user-updates" "WARN" "disabled in config but the timer is still enabled (make packages removes it)"
    else record "user-updates" "PASS" "disabled in config"; fi
  elif [[ "$EUID" -eq 0 && -n "${SUDO_USER:-}" ]]; then
    record "user-updates" "SKIP" "user-scope systemd is unreachable under sudo; re-run: make smoke-test-user"
  elif systemctl --user is-failed --quiet laptop-user-update.service; then
    record "user-updates" "FAIL" "last run failed: journalctl --user -t laptop-user-update"
  elif systemctl --user is-enabled laptop-user-update.timer &>/dev/null; then
    record "user-updates" "PASS"
  else record "user-updates" "WARN" "laptop-user-update.timer not enabled (make packages)"; fi
fi
# macOS: the same script from the launchd agent com.laptop-setup.user-update (GUI login domain, or user domain over SSH)
if ! $IS_LINUX && [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  _uu_label=com.laptop-setup.user-update
  if $_user_updates_off; then
    if [[ -f "$HOME/.local/share/laptop-setup/launchd/$_uu_label.plist" || -f "$HOME/Library/LaunchAgents/$_uu_label.plist" ]]; then
      record "user-updates" "WARN" "disabled in config but the launchd agent is still installed (make packages removes it)"
    else record "user-updates" "PASS" "disabled in config"; fi
  elif [[ "$EUID" -eq 0 ]]; then
    record "user-updates" "SKIP" "the user's launchd domain is not root's; re-run: make smoke-test-user"
  elif ! _uu_job=$(launchctl print "gui/$(id -u)/$_uu_label" 2>/dev/null || launchctl print "user/$(id -u)/$_uu_label" 2>/dev/null); then
    record "user-updates" "WARN" "launchd agent $_uu_label not loaded (make apply CHUNK=packages NOSUDO=1)"
  elif [[ "$_uu_job" =~ last\ exit\ code\ =\ [1-9] ]]; then
    record "user-updates" "FAIL" "last run failed: ~/.local/state/log/laptop-user-update.log"
  else record "user-updates" "PASS"; fi
  unset _uu_label _uu_job
fi
unset _tool_absent _tools

_is_x() { # executable where exec_cmd runs it: inside the container with --container
  if [[ -n "$CONTAINER" ]]; then exec_cmd test -x "$1"; else [[ -x "$1" ]]; fi
}
_test_if_installed() { # guard_path record_name cmd...
  _is_x "$1" || return 0
  local _p="$1" _n="$2"; shift 2
  if exec_cmd "$@" &>/dev/null; then record "$_n" "PASS"
  else record "$_n" "FAIL" "$_p present but command failed"; fi
}
# Go install tools (guard on binary presence — emit nothing when absent, FAIL when present-but-broken)
for tool in "gofumpt:--version" "gopls:version" "stern:--version" "govulncheck:-version" "gci:--version" "golangci-lint:--version" "subctl:version"; do
  name="${tool%%:*}"; args="${tool#*:}"; _gobin="$HOME/go/bin/$name"
  _test_if_installed "$_gobin" "go-$name" "$_gobin" $args
done
# Versioned subctl binaries (subctl18 — guard on binary presence, emit nothing when absent)
for _bin in "$HOME"/.local/bin/subctl[0-9]*; do
  _test_if_installed "$_bin" "$(basename "$_bin")" "$_bin" version
done

if _is_x /usr/local/bin/oc; then
  if exec_cmd oc version --client &>/dev/null; then record "oc" "PASS"
  else record "oc" "FAIL" "oc binary present but 'oc version --client' failed"; fi
  # kubectl (OCP tarball, or dl.k8s.io with packages_kubectl_source: upstream) is installed alongside oc at /usr/local/bin/kubectl
  if ! _is_x /usr/local/bin/kubectl; then
    record "kubectl-ocp" "FAIL" "/usr/local/bin/kubectl absent despite oc present — OCP tarball extraction incomplete"
  elif exec_cmd /usr/local/bin/kubectl version --client &>/dev/null; then
    record "kubectl-ocp" "PASS"
  else
    record "kubectl-ocp" "FAIL" "OCP kubectl present but version check failed"
  fi
fi
# work-profile binaries (guard on presence, emit nothing when absent)
for _b in "cosign:cosign version" "tkn:tkn version --component=client" \
           "operator-sdk:operator-sdk version" "opm:opm version" "ec:ec version"; do
  _bname="${_b%%:*}"; _bvcmd="${_b#*:}"
  _test_if_installed "/usr/local/bin/$_bname" "$_bname" $_bvcmd
done
# gcloud minimum-version floor (guards against repomd.xml suppression — repo_gpgcheck disabled upstream)
if command -v gcloud &>/dev/null; then
  if [[ -n "${_timeout_bin:-}" ]]; then
    _gcloud_ver=$("$_timeout_bin" 15 gcloud version 2>/dev/null | awk '/^Google Cloud SDK/ {print $4}' || true)
  else
    _gcloud_ver=$(gcloud version 2>/dev/null | awk '/^Google Cloud SDK/ {print $4}' || true)
  fi
    # full dotted compare like the role's version() test (sort -V picks the lower of the two)
  if [[ "$_gcloud_ver" =~ ^[0-9]+(\.[0-9]+)*$ && "$(printf '%s\n%s\n' "$_gcloud_min_version" "$_gcloud_ver" | sort -V | head -1)" == "$_gcloud_min_version" ]]; then
    record "gcloud-version-floor" "PASS"
  else
    record "gcloud-version-floor" "FAIL" "gcloud ${_gcloud_ver} below minimum floor ${_gcloud_min_version} — check for repo metadata suppression (repo_gpgcheck disabled)"
  fi
fi

# GitHub CLI authenticated (the tools loop reports a missing binary separately).
if ! command -v gh &>/dev/null; then
  record "gh-auth" "SKIP" "gh not installed"
else
  _gh_keyring="unlocked"
  # A token from the environment or in gh's own file needs no keyring (gh-keyring-guard says the same).
  _gh_token="${GH_TOKEN:-}${GITHUB_TOKEN:-}"
  # toolbox does not pass these variables to gh inside the container (distrobox does).
  [[ -z "${CONTAINER:-}" ]] || command -v distrobox &>/dev/null || _gh_token=""
  if $IS_LINUX && [[ -z "$_gh_token" ]] &&
    ! grep -Eqs '^[[:space:]]+oauth_token:' "${GH_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/gh}/hosts.yml"; then
    # gh's Secret Service library can open an unlock dialog with stdin closed. Read only Locked.
    _gh_keyring="unknown"
    # gh uses the "login" collection, and the default one only where there is no "login".
    # GetAll, not Get: a new connection's first Get can abort gnome-keyring 50 (docs/logins.md).
    for _gh_collection in collection/login aliases/default; do
      _gh_lock=$(exec_cmd ${_timeout_bin:+"$_timeout_bin" 10} busctl --user call org.freedesktop.secrets \
        "/org/freedesktop/secrets/$_gh_collection" org.freedesktop.DBus.Properties GetAll s \
        org.freedesktop.Secret.Collection 2>/dev/null) || _gh_lock=""
      case "$_gh_lock" in
        *'"Locked" b true'*) _gh_keyring="locked" ;;
        *'"Locked" b false'*) _gh_keyring="unlocked" ;;
        *)
          _gh_lock=$(exec_cmd ${_timeout_bin:+"$_timeout_bin" 10} gdbus call --session --dest org.freedesktop.secrets \
            --object-path "/org/freedesktop/secrets/$_gh_collection" --method org.freedesktop.DBus.Properties.GetAll \
            org.freedesktop.Secret.Collection 2>/dev/null) || _gh_lock=""
          case "$_gh_lock" in *"'Locked': <true>"*) _gh_keyring="locked" ;; *"'Locked': <false>"*) _gh_keyring="unlocked" ;; esac ;;
      esac
      [[ "$_gh_keyring" == unknown ]] || break
    done
  fi
  if [[ "$_gh_keyring" == locked ]]; then record "gh-auth" "WARN" "unknown: keyring locked"
  elif [[ "$_gh_keyring" == unknown ]]; then record "gh-auth" "WARN" "unknown: keyring status unavailable"
  else
    # It asks api.github.com: bounded, and a failure alone is no reason to log in again.
    _gh_rc=0
    exec_cmd ${_timeout_bin:+"$_timeout_bin" 30} gh auth status &>/dev/null || _gh_rc=$?
    case "$_gh_rc" in
      0) record "gh-auth" "PASS" ;;
      124) record "gh-auth" "WARN" "unknown: gh auth status timed out" ;;
      *) record "gh-auth" "WARN" "gh auth status failed: offline, or not authenticated (then: gh auth login; answer No to git credentials)" ;;
    esac
  fi
  unset _gh_keyring _gh_collection _gh_lock _gh_rc _gh_token
fi

# registry.redhat.io authenticated (work-profile only)
if [[ "$profile" != work ]]; then
  record "registry-redhat-auth" "PASS" "not applicable (personal profile)"
elif [[ -n "$CONTAINER" ]]; then
  record "registry-redhat-auth" "SKIP" "host-only"
elif ! command -v oc &>/dev/null; then
  record "registry-redhat-auth" "PASS" "not applicable (oc not installed)"
elif ! command -v podman &>/dev/null; then
  record "registry-redhat-auth" "SKIP" "podman not installed"
else
  if podman login --get-login registry.redhat.io &>/dev/null; then
    record "registry-redhat-auth" "PASS"
  else
    record "registry-redhat-auth" "WARN" "not authenticated (run: podman login registry.redhat.io)"
  fi
fi

# FQIN enforcement: the user-level registries.conf.d/50-fqin.conf drop-in clears unqualified-search-registries,
# so only warn when it is absent and the system file allows unqualified names. With a system registries.conf the role
# deploys the drop-in only under containers_enforce_fqin_override: true (default false), so without it that is the
# configured state: PASS with a note, not a WARN a correct apply could never clear.
if $IS_LINUX && command -v podman &>/dev/null; then
  if ! $_containers_enforce_fqin; then
    record "fqin-enforcement" "PASS" "FQIN enforcement disabled (containers_enforce_fqin: false)"
  elif [[ ! -f "$HOME/.config/containers/registries.conf.d/50-fqin.conf" ]] && [[ -f /etc/containers/registries.conf ]] && grep -qE '^unqualified-search-registries\s*=' /etc/containers/registries.conf; then
    if [[ "$_fqin_override" == yes ]]; then
      record "fqin-enforcement" "WARN" "containers_enforce_fqin_override: true but the FQIN drop-in is not deployed — 'podman pull nginx' resolves against docker.io (run: make apply CHUNK=containers)"
    else
      record "fqin-enforcement" "PASS" "not enforced: the system /etc/containers/registries.conf keeps short names (containers_enforce_fqin_override: false); set it true in config.yml to enforce"
    fi
  else
    record "fqin-enforcement" "PASS"
  fi
fi

# Pull policy (the containers chunk's main control): the user-level policy.json overrides /etc/containers/policy.json.
if $IS_LINUX && command -v podman &>/dev/null; then
  _pj="$HOME/.config/containers/policy.json"
  if ! $_containers_policy_enabled; then
    record "containers-policy" "PASS" "pull policy disabled (containers_policy_enabled: false)"
  elif [[ ! -f "$_pj" ]]; then
    record "containers-policy" "WARN" "$_pj missing — image pulls are not restricted; run: make apply CHUNK=containers"
  elif tr -d ' \n\t' < "$_pj" | grep -q '"default":\[{"type":"reject"'; then
    record "containers-policy" "PASS"
  else
    record "containers-policy" "WARN" "$_pj does not default to reject — run: make apply CHUNK=containers"
  fi
  unset _pj
fi

# YubiKey
if [[ -n $(exec_cmd ykman list --serials 2>/dev/null | grep '^[0-9]' || true) ]]; then record "yubikey" "PASS"
else record "yubikey" "WARN" "not detected (plugged in?)"; fi

# libvirt/kvm group membership (virtualization packages add user to groups but require logout to activate)
if $IS_LINUX && [[ -z "${MOLECULE_PROJECT_DIRECTORY:-}" ]]; then
  if getent group libvirt &>/dev/null && getent group kvm &>/dev/null; then
    # Check if user is in /etc/group but not active in current session
    if getent group libvirt | cut -d: -f4 | tr ',' '\n' | grep -qxF -- "$USER" && getent group kvm | cut -d: -f4 | tr ',' '\n' | grep -qxF -- "$USER"; then
      # User is in groups per /etc/group — check if active in session
      if groups | tr ' ' '\n' | grep -qx libvirt && groups | tr ' ' '\n' | grep -qx kvm; then
        record "libvirt-kvm-groups" "PASS"
      else
        record "libvirt-kvm-groups" "WARN" "User in libvirt/kvm groups but not active in session. Log out and back in, or run: newgrp libvirt. Verify with: groups | grep libvirt"
      fi
    fi
  fi
fi

# vault-pass.sh stub (skip in molecule — stub is intentional in CI)
if [[ -z "${MOLECULE_PROJECT_DIRECTORY:-}" ]]; then
  _vp="$SCRIPT_DIR/vault-pass.sh"
  if [[ -f "$_vp" ]]; then
    # Never execute it (YubiKey touch, secret in memory): inspect for stub markers only
    if grep -qE "^pass=['\"]CHANGE_ME['\"]|ci-dummy-vault-password" "$_vp" 2>/dev/null; then
      record "vault-pass-stub" "WARN" "vault-pass.sh is still a placeholder stub — run: make setup-yubikeys (before encrypting vault.yml; see SECURITY.md 'Setting Up vault-pass.sh')"
    elif [[ ! -x "$_vp" ]]; then
      record "vault-pass-stub" "WARN" "vault-pass.sh is not executable — run: chmod 700 scripts/vault-pass.sh"
    else
      record "vault-pass-stub" "PASS"
      if grep -v '^[[:space:]]*#' "$_vp" 2>/dev/null | grep -q 'ykchalresp'; then
        record "vault-pass-tooling" "WARN" "vault-pass.sh uses deprecated ykchalresp — run: make setup-yubikeys"
      else
        record "vault-pass-tooling" "PASS"
      fi
    fi
  fi
  # Shared vault (docs/shared-vault.md): once the helper is the shared one, the working copy must match the shared
  # repository's vault and the tools must be here. Never opens anything (no PIN or touch).
  if [[ -f "$_vp" ]] && grep -qxF '# laptop-setup shared vault helper (scripts/vault-shared.sh)' "$_vp"; then
    # An older helper hands age every enrolled YubiKey, so age asks "insert YubiKey with serial ..." (press 1 / 2) for each
    # one that is not plugged in. The current one hands it only the plugged-in enrolled keys (yubikey-lib.sh).
    if ! "$SCRIPT_DIR/vault-shared.sh" refresh-helper --check >/dev/null 2>&1; then
      # make pull itself runs the old recipe on the first pull after a Makefile change, so name the script
      record "vault-helper-current" "FAIL" "vault-pass.sh is an old shared-vault helper that asks to insert every enrolled YubiKey; run: scripts/vault-shared.sh refresh-helper (make pull does it too; no key needed)"
    else
      record "vault-helper-current" "PASS"
    fi
    # shellcheck source=scripts/vault-path.sh
    . "$SCRIPT_DIR/vault-path.sh"
    _vs_vault=$(vault_path "$SCRIPT_DIR/..") || exit 1
    # The helper's age line names the secrets clone; yk_wait_ids (older helpers: the exec line) the identities.
    _vs_secrets=$(sed -n -e "s/^exec age -d -i '[^']*' '\(.*\)\/vault-pass.age'$/\1/p" \
      -e "s/^printf '%s\\\\n' \"\$_ids\" | age -d -i - '\(.*\)\/vault-pass.age'$/\1/p" "$_vp")
    _vs_ids=$(sed -n -e "s/^exec age -d -i '\([^']*\)' .*/\1/p" -e "s/^_ids=\$(yk_wait_ids '\([^']*\)' .*/\1/p" "$_vp")
    if [[ -z "$_vs_secrets" || ! -f "$_vs_secrets/vault-pass.age" ]]; then
      record "vault-shared" "FAIL" "vault-pass.sh points at a missing laptop-secrets clone ($_vs_secrets); run: make vault-join"
    elif ! command -v age >/dev/null || ! command -v age-plugin-yubikey >/dev/null; then
      record "vault-shared" "FAIL" "age or age-plugin-yubikey is missing, so the vault cannot open; run: make packages"
    elif ! grep -q '^AGE-PLUGIN-YUBIKEY-' "$_vs_ids" 2>/dev/null; then
      record "vault-shared" "FAIL" "no YubiKey identity stubs in $_vs_ids; plug in an enrolled key and run: make vault-join"
    elif ! cmp -s "$_vs_secrets/vault.yml" "$SCRIPT_DIR/../$_vs_vault"; then
      record "vault-shared" "WARN" "$_vs_vault differs from the shared vault; run: make vault-pull"
    else
      record "vault-shared" "PASS"
    fi
    unset _vs_secrets _vs_ids _vs_vault
  fi
  unset _vp
fi

# Tailscale connectivity (cross-platform via CLI)
if ! command -v tailscale &>/dev/null; then
  record "tailscale" "WARN" "tailscale not installed (run: make packages)"
elif exec_cmd tailscale status &>/dev/null; then record "tailscale" "PASS" "tailscaled running (VPN/auth state not verified)"
elif $IS_LINUX; then record "tailscale" "WARN" "tailscaled not running or VPN not established (check: systemctl status tailscaled)"
else record "tailscale" "WARN" "tailscaled not running or not logged in (check: sudo launchctl print system/com.tailscale.tailscaled, then tailscale up)"; fi

# Beside IT's NetBird (also 100.64.0.0/10), Tailscale's netfilter rules drop NetBird's traffic. make packages turns them
# off; a first plain `tailscale up` on a never-logged-in node turns them back on. With tailscaled down nothing is read
# (the tailscale check reports it).
if $IS_LINUX && [[ -z "$CONTAINER" && -x "${SMOKE_NETBIRD:-/usr/bin/netbird}" ]] && command -v tailscale &>/dev/null; then
  _ts_nf=$(tailscale debug prefs 2>/dev/null | grep -o '"NetfilterMode": *[0-9]*' | grep -o '[0-9]*$' || true)
  case $_ts_nf in
    0) record "tailscale-netbird-netfilter" "PASS" ;;
    '') ;;
    *) record "tailscale-netbird-netfilter" "FAIL" "Tailscale netfilter mode $_ts_nf drops NetBird's 100.64.0.0/10 traffic: tailscale set --netfilter-mode=off (sudo unless you are Tailscale's operator; log in with tailscale up --netfilter-mode=off)" ;;
  esac
  unset _ts_nf
fi

# NetBird's routes sit ahead of Tailscale's table 52 (its policy rules come first), and its own network lies inside
# Tailscale's 100.64.0.0/10: a Tailscale peer given an address there is routed into NetBird and cannot be reached.
# Checked only while Tailscale runs.
if $IS_LINUX && [[ -z "$CONTAINER" && -x "${SMOKE_NETBIRD:-/usr/bin/netbird}" ]] && command -v tailscale &>/dev/null &&
  command -v jq &>/dev/null; then
  _ts_peers=$(tailscale status --json 2>/dev/null |
    jq -r 'select(.BackendState == "Running") | .Peer // {} | .[] | .TailscaleIPs[]? | select(test("^[0-9.]+$"))' 2>/dev/null || true)
  _ts_bad=()
  for _ip in $_ts_peers; do
    [[ $(ip route get "$_ip" 2>/dev/null) == *" dev tailscale0 "* ]] || _ts_bad+=("$_ip")
  done
  if [[ -n "$_ts_peers" ]]; then
    if (( ${#_ts_bad[@]} == 0 )); then record "tailscale-netbird-routes" "PASS"
    else record "tailscale-netbird-routes" "WARN" "Tailscale peers ${_ts_bad[*]} route outside tailscale0 (into NetBird's range) and are unreachable over Tailscale: give each a new address in the Tailscale admin console (Machines, Edit machine IPv4)"; fi
  fi
  unset _ts_peers _ts_bad _ip
fi

# Connections a VPN route change stranded: opened before NetBird (or Tailscale) routed their peer into the tunnel,
# they still carry the old interface's source address and the tunnel drops them. Chrome keeps such a connection
# pooled, so a site behind it (Jira's SSO after `netbird up`) hangs while curl and new browsers work.
if $IS_LINUX && [[ -z "$CONTAINER" ]] && { [[ -x "${SMOKE_NETBIRD:-/usr/bin/netbird}" ]] || command -v tailscale &>/dev/null; }; then
  _vs_rc=0
  _vs_out=$("${SMOKE_VPN_STRANDED:-$SCRIPT_DIR/../roles/dotfiles/files/vpn-stranded}" 2>&1) || _vs_rc=$?
  case $_vs_rc in
    0) record "vpn-stranded-connections" "PASS" ;;
    1) record "vpn-stranded-connections" "FAIL" "connections stranded by a VPN route change (they hang): $(tr '\n' ';' <<<"$_vs_out" | sed 's/;$//'). Chrome: chrome://net-internals/#sockets, Flush socket pools (or restart Chrome); restart other listed apps" ;;
    3) record "vpn-stranded-connections" "WARN" "VPN connections whose tunnel routes are gone (the VPN is reconnecting or dropped them; they recover when its routes return): $(tr '\n' ';' <<<"$_vs_out" | sed 's/;$//')" ;;
    *) record "vpn-stranded-connections" "SKIP" "${_vs_out:-vpn-stranded failed}" ;;
  esac
  unset _vs_rc _vs_out
fi

# The packages role makes the login user Tailscale's operator (tailscale up/set without sudo) unless
# packages_tailscale_operator is ''. With tailscaled down nothing is read (the tailscale check reports it).
if $IS_LINUX && [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY && command -v tailscale &>/dev/null; then
  if [[ -z "$_ts_want" ]]; then record "tailscale-operator" "PASS" "not managed (packages_tailscale_operator: '')"
  elif _ts_prefs=$(tailscale debug prefs 2>/dev/null); then
    _ts_op=$(grep -o '"OperatorUser": *"[^"]*"' <<<"$_ts_prefs" | sed 's/.*"\([^"]*\)"$/\1/' || true)
    if [[ "$_ts_op" == "$_ts_want" ]]; then record "tailscale-operator" "PASS"
    else record "tailscale-operator" "WARN" "Tailscale operator is '${_ts_op}', not $_ts_want (tailscale up needs sudo; a sudo tailscale up on a new node clears it): make packages"; fi
  fi
  unset _ts_prefs _ts_op
fi
unset _ts_want

# The packages role puts tailscale0 in the trusted zone where it enables tailscaled (the system role's
# firewall-tailscale-* checks cover the same rule for sys_remote_access). User level, so make verify CHUNK=packages
# runs it; always recorded outside a container, PASS n/a where there is nothing to check, so --only passes there.
if [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  if ! $IS_LINUX; then record "tailscale-trusted-zone" "PASS" "not applicable (Linux firewalld only)"
  elif ! command -v tailscale &>/dev/null; then record "tailscale-trusted-zone" "PASS" "not applicable (Tailscale not installed)"
  elif ! command -v firewall-cmd &>/dev/null || [[ "$(systemctl is-active firewalld.service 2>/dev/null)" != active ]]; then
    record "tailscale-trusted-zone" "PASS" "not applicable (firewalld not running)"
  else
    _ts_rc=0; firewall-cmd --permanent --zone=trusted --query-interface=tailscale0 &>/dev/null || _ts_rc=$?
    if [[ $_ts_rc -eq 1 ]]; then
      record "tailscale-trusted-zone" "FAIL" "tailscale0 not in the permanent trusted zone: inbound Tailscale traffic (Taildrop, peerapi) is dropped; run: make packages"
    elif [[ $_ts_rc -eq 253 ]]; then record "tailscale-trusted-zone" "WARN" "firewalld query requires root (authorization denied)"
    elif [[ $_ts_rc -ne 0 ]]; then record "tailscale-trusted-zone" "WARN" "firewall-cmd query failed (rc=$_ts_rc): is firewalld responding? (systemctl status firewalld)"
    elif ip link show tailscale0 &>/dev/null; then
      _ts_rc=0
      _ts_zone=$(firewall-cmd --get-zone-of-interface=tailscale0 2>/dev/null) || _ts_rc=$?
      if [[ $_ts_rc -eq 253 ]]; then
        record "tailscale-trusted-zone" "WARN" "firewalld query requires root (authorization denied)"
      elif [[ $_ts_rc -ne 0 ]]; then
        record "tailscale-trusted-zone" "WARN" "firewall-cmd runtime zone query failed (rc=$_ts_rc): is firewalld responding? (systemctl status firewalld)"
      elif [[ "$_ts_zone" != trusted ]]; then
        record "tailscale-trusted-zone" "FAIL" "tailscale0 is in zone '$_ts_zone' at runtime, expected 'trusted'; run: make packages"
      else record "tailscale-trusted-zone" "PASS"; fi
    else record "tailscale-trusted-zone" "PASS"; fi
    unset _ts_rc _ts_zone
  fi
fi

# Traditional scrolling (natural scrolling off), the desktop role's default on GNOME and macOS. Read as the user:
# under sudo, gsettings and defaults would read root's values.
if [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  if [[ "$EUID" -eq 0 && -n "${SUDO_USER:-}" ]]; then
    record "scroll-direction" "SKIP" "user settings are unreachable under sudo; re-run: make smoke-test-user"
  elif ! $IS_LINUX; then
    if [[ "$(defaults read -g com.apple.swipescrolldirection 2>/dev/null)" == 0 ]]; then record "scroll-direction" "PASS"
    else record "scroll-direction" "WARN" "natural scrolling is on (com.apple.swipescrolldirection): make desktop"; fi
  elif [[ -x /usr/bin/gnome-shell ]] && command -v gsettings &>/dev/null; then
    _scroll=$(gsettings get org.gnome.desktop.peripherals.touchpad natural-scroll 2>/dev/null || true)
    _scroll+=" $(gsettings get org.gnome.desktop.peripherals.mouse natural-scroll 2>/dev/null || true)"
    if [[ "$_scroll" == "false false" ]]; then record "scroll-direction" "PASS"
    else record "scroll-direction" "WARN" "GNOME natural scrolling (touchpad, mouse): $_scroll; make desktop"; fi
    unset _scroll
  fi
fi

# Chrome (desktop role, docs/chrome.md): the settings the last make apply CHUNK=chrome rendered, compared with Chrome's profiles,
# extensions and policy by the role's own helper (read-only). Not as root: the profiles are the login user's.
if [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY && [[ "$EUID" -ne 0 ]]; then
  _chrome_spec="$HOME/.config/laptop-setup/chrome.json"
  _chrome_py=(python3 -I "$SCRIPT_DIR/../roles/desktop/files/chrome.py")
  if $IS_LINUX; then _chrome_app=/opt/google/chrome/chrome; else _chrome_app="/Applications/Google Chrome.app"; fi
  if [[ ! -e "$_chrome_app" ]]; then
    for _c in chrome-profiles chrome-extensions chrome-policy; do record "$_c" "PASS" "not applicable (Chrome not installed)"; done
  elif ! $_chrome_chunk_on; then
    for _c in chrome-profiles chrome-extensions chrome-policy; do
      record "$_c" "PASS" "not applicable (chrome chunk not enabled in rollout_enable)"
    done
  elif [[ ! -f "${_chrome_py[2]}" ]]; then  # a copy of this script run alone (Molecule's script module)
    for _c in chrome-profiles chrome-extensions chrome-policy; do record "$_c" "SKIP" "helper missing: ${_chrome_py[2]}"; done
  elif [[ ! -f "$_chrome_spec" ]]; then
    for _c in chrome-profiles chrome-extensions chrome-policy; do record "$_c" "WARN" "Chrome is not set up yet: make apply CHUNK=chrome"; done
  else
    _chrome_tcc=""
    $IS_LINUX || _chrome_tcc=" (macOS: give the terminal Full Disk Access)"
    _chrome_out=$("${_chrome_py[@]}" prefs "$_chrome_spec" --check 2>&1) || true
    _chrome_status=$(grep -v '^chrome\.py: ' <<<"$_chrome_out" | head -1 || true)
    [[ $_chrome_status != running ]] && grep -qx 'personal-unknown' <<<"$_chrome_out" && _chrome_status=personal-unknown
    # Search engines (files/chrome.py search): drift is reported under the same check
    if [[ $_chrome_status == unchanged ]]; then
      _chrome_search=$("${_chrome_py[@]}" search "$_chrome_spec" --check 2>/dev/null) || _chrome_search=error
      _chrome_search=$(head -1 <<<"$_chrome_search")
      case $_chrome_search in
        unchanged|absent) ;;
        changed|running|blocked) _chrome_status=search-$_chrome_search ;;
        *) _chrome_status=search-unknown ;;
      esac
    fi
    if [[ $_chrome_status == unchanged ]]; then
      case $("${_chrome_py[@]}" names "$_chrome_spec" --check 2>/dev/null | head -1) in
        changed|running) _chrome_status=names-changed ;;
      esac
    fi
    case $_chrome_status in
      personal-unknown) record "chrome-profiles" "WARN" "cannot read Chrome's Local State, so no profile counts as personal: start and quit Chrome once, then make apply CHUNK=chrome" ;;
      unchanged) record "chrome-profiles" "PASS" ;;
      search-changed) record "chrome-profiles" "WARN" "search engines differ: make apply CHUNK=chrome" ;;
      names-changed) record "chrome-profiles" "WARN" "profile names differ: quit Chrome, then make apply CHUNK=chrome" ;;
      search-running) record "chrome-profiles" "WARN" "search engines differ: quit Chrome, then make apply CHUNK=chrome" ;;
      search-blocked) record "chrome-profiles" "SKIP" "cannot read Chrome's search engines$_chrome_tcc" ;;
      search-unknown) record "chrome-profiles" "WARN" "cannot check Chrome's search engines: make apply CHUNK=chrome shows why" ;;
      absent) record "chrome-profiles" "PASS" "no Chrome profile yet" ;;
      running) record "chrome-profiles" "WARN" "profile settings (zoom, color scheme, site settings) differ: quit Chrome, then make apply CHUNK=chrome" ;;
      changed) record "chrome-profiles" "WARN" "profile settings (zoom, color scheme, site settings) differ: make apply CHUNK=chrome" ;;
      blocked) record "chrome-profiles" "SKIP" "cannot read Chrome's profiles$_chrome_tcc" ;;
      *) record "chrome-profiles" "WARN" "cannot check Chrome's profiles: make apply CHUNK=chrome shows why" ;;
    esac
    _chrome_out=$("${_chrome_py[@]}" extensions "$_chrome_spec" 2>&1) || true
    case "$_chrome_out" in
      ok) record "chrome-extensions" "PASS" ;;
      absent) record "chrome-extensions" "PASS" "no Chrome profile yet" ;;
      blocked) record "chrome-extensions" "SKIP" "cannot read Chrome's profiles$_chrome_tcc" ;;
      chrome.py:*Local\ State*$'\n'blocked) record "chrome-extensions" "WARN" "cannot read Chrome's Local State, so no profile counts as personal: start and quit Chrome once, then make apply CHUNK=chrome" ;;
      chrome.py:*) record "chrome-extensions" "WARN" "$_chrome_out" ;;
      *) record "chrome-extensions" "WARN" "$(tr '\n' ';' <<<"$_chrome_out" | sed 's/;$//'): make chrome-extensions installs missing ones, docs/chrome.md" ;;
    esac
    _chrome_out=$("${_chrome_py[@]}" policy "$_chrome_spec" 2>&1) || true
    if [[ "$_chrome_out" == ok ]]; then record "chrome-policy" "PASS"
    else record "chrome-policy" "WARN" "$(tr '\n' ';' <<<"$_chrome_out" | sed 's/;$//')"; fi
    unset _chrome_out _chrome_tcc _chrome_status _chrome_search
  fi
  unset _chrome_spec _chrome_py _chrome_app _c
fi
unset _chrome_chunk_on

# macOS settings that need root to apply but not to read, so a no-sudo run (NOSUDO=1) shows what is left
if ! $IS_LINUX && [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  _fw=/usr/libexec/ApplicationFirewall/socketfilterfw
  if [[ "$("$_fw" --getglobalstate 2>/dev/null)" == *"State = 1"* || "$("$_fw" --getglobalstate 2>/dev/null)" == *enabled* ]] &&
     [[ "$("$_fw" --getstealthmode 2>/dev/null)" =~ [Ss]tealth[[:space:]]+[Mm]ode.*(on|enabled|=[[:space:]]*1) ]]; then
    record "macos-firewall" "PASS"
  else record "macos-firewall" "FAIL" "application firewall or stealth mode off — run: make apply CHUNK=desktop (needs sudo)"; fi
  unset _fw
  if ! $_macos_always_on; then record "macos-always-on" "PASS" "desktop_macos_always_on is off"
  else
    _ac=$(pmset -g custom 2>/dev/null | awk '/^AC Power:/{ac=1; next} /^[^ \t]/{ac=0} ac')
    # desktop_macos_always_on_pmset's defaults; as in the role, a key this Mac does not report is skipped
    _ac_bad=$(awk 'BEGIN { want["sleep"] = 0; want["disksleep"] = 0; want["autorestart"] = 1; want["womp"] = 1 }
      ($1 in want) && $2 != want[$1] { printf "%s %s, ", $1, $2 }' <<<"$_ac")
    if $_macos_pmset_custom; then
      record "macos-always-on" "SKIP" "unknown: desktop_macos_always_on_pmset is set in config.yml, which this check does not read"
    elif [[ -z "$_ac" ]]; then record "macos-always-on" "SKIP" "unknown: pmset -g custom shows no AC Power settings"
    elif [[ -z "$_ac_bad" ]]; then record "macos-always-on" "PASS"
    else record "macos-always-on" "FAIL" "AC power ${_ac_bad%, } (wants sleep 0, disksleep 0, autorestart 1, womp 1) — run: make apply CHUNK=desktop (needs sudo)"; fi
    unset _ac _ac_bad
  fi
  unset _macos_pmset_custom
  # Screen as the Linux idle settings: screen saver at the lock timeout, locking at once; display off later.
  # A desktop Mac (desktop_macos_stay_unlocked) never starts the screen saver or sleeps on AC power, and does not lock.
  _unlocked=false
  case $_macos_stay_unlocked in
    yes) _unlocked=true ;;
    auto)
      _model=$(system_profiler -timeout 10 SPHardwareDataType -detailLevel mini 2>/dev/null | sed -nE 's/^[[:space:]]*Model Name:[[:space:]]*//p' | head -n 1 || true)
      if [[ -n "$_model" && $'\n'"$_macos_desktop_models"$'\n' == *$'\n'"$_model"$'\n'* ]]; then _unlocked=true; fi ;;
  esac
  _want_ss=$_idle_lock _want_ds=$(( (_idle_display + 59) / 60 ))
  if $_unlocked; then _want_ss=0 _want_ds=0; fi
  _ss=$(defaults -currentHost read com.apple.screensaver idleTime 2>/dev/null || true)
  _ac=$(pmset -g custom 2>/dev/null | awk '/^AC Power:/{ac=1; next} /^[^ \t]/{ac=0} ac' || true)
  _ds=$(printf '%s\n' "$_ac" | awk '$1 == "displaysleep" {print $2}')
  _sl=$(printf '%s\n' "$_ac" | awk '$1 == "sleep" {print $2}')
  _lk=$(sysadminctl -screenLock status 2>&1 || true)
  if [[ "$_ss" != "$_want_ss" ]]; then
    record "macos-screen" "FAIL" "screen saver after ${_ss:-default} s, not $_want_ss — run: make apply CHUNK=desktop NOSUDO=1"
  elif [[ -z "$_ds" ]]; then record "macos-screen" "WARN" "this Mac reports no AC display sleep (pmset -g custom)"
  elif [[ "$_ds" != "$_want_ds" ]]; then
    record "macos-screen" "FAIL" "display sleeps after ${_ds:-?} min, not $_want_ds — run: make apply CHUNK=desktop (needs sudo)"
  elif $_unlocked && [[ -n "$_sl" && "$_sl" != 0 ]]; then
    record "macos-screen" "FAIL" "desktop Mac sleeps after $_sl min on AC power — run: make apply CHUNK=desktop (needs sudo)"
  elif ! $_unlocked && ! $_macos_always_on && [[ "$_sl" == 0 ]]; then
    # make apply sets sleep 0 but never puts it back (the old value is not recorded): left over from a desktop setting
    record "macos-screen" "WARN" "AC power never sleeps, yet neither desktop_macos_stay_unlocked nor desktop_macos_always_on is on — undo: sudo pmset -c sleep $_want_ds"
  else record "macos-screen" "PASS"; fi
  # Not in any chunk's verify list: make apply cannot set it (sysadminctl needs the login password)
  if $_unlocked; then
    if [[ "$_lk" == *"screenLock is off"* ]]; then record "macos-screen-lock" "PASS" "desktop Mac: no password after the screen saver or display sleep"
    else record "macos-screen-lock" "WARN" "desktop Mac still asks for the password (${_lk##*] }) — run: screenlock off (sysadminctl -screenLock off -password -; asks for your login password)"; fi
  elif [[ "$_lk" == *immediate* || "$_lk" == *"delay is 0 seconds"* ]]; then record "macos-screen-lock" "PASS"
  else record "macos-screen-lock" "WARN" "the screen locks late (${_lk##*] }) — run: screenlock on (sysadminctl -screenLock immediate -password -; asks for your login password)"; fi
  unset _unlocked _model _want_ss _want_ds _ss _ac _ds _sl _lk
  # A HostName that is not .local: with none, a program's lookup of its own name asks the local network (a prompt)
  # full path: an agent shell's PATH has no /usr/sbin
  _hn=$("${_scutil:-/usr/sbin/scutil}" --get HostName 2>/dev/null) || _hn=
  if [[ -n "$_hn" && "$_hn" != *.[Ll][Oo][Cc][Aa][Ll] ]]; then record "macos-hostname" "PASS"
  else record "macos-hostname" "WARN" "no HostName, or one ending in .local — run: make apply CHUNK=desktop (needs sudo)"; fi
  unset _hn
  # macOS updates download and install themselves, but never restart the Mac on their own (desktop_macos_auto_updates;
  # desktop_macos_update_settings lists the same switches): domain:key:wanted value
  if ! $_macos_auto_updates; then
    record "macos-auto-updates" "PASS" "desktop_macos_auto_updates is off"
  else
    _au_bad=()
    for _au in SoftwareUpdate:AutomaticCheckEnabled:1 SoftwareUpdate:AutomaticDownload:1 \
      SoftwareUpdate:AutomaticallyInstallMacOSUpdates:0 SoftwareUpdate:CriticalUpdateInstall:1 \
      SoftwareUpdate:ConfigDataInstall:1 commerce:AutoUpdate:1; do
      _au_key=${_au#*:}
      _au_key=${_au_key%:*}
      _au_have=$(defaults read "/Library/Preferences/com.apple.${_au%%:*}" "$_au_key" 2>/dev/null) || _au_have=
      # softwareupdated drops AutomaticCheckEnabled once it is on (macOS 27), so unset asks softwareupdate itself
      if [[ "$_au_key" == AutomaticCheckEnabled && -z "$_au_have" &&
        "$(softwareupdate --schedule 2>/dev/null || true)" == *"checking for updates is turned on"* ]]; then
        _au_have=1
      fi
      if [[ "$_au_have" != "${_au##*:}" ]]; then
        case $_au_have in 1) _au_bad+=("$_au_key is on") ;; 0) _au_bad+=("$_au_key is off") ;; *) _au_bad+=("$_au_key is unset") ;; esac
      fi
    done
    if (( ${#_au_bad[@]} == 0 )); then record "macos-auto-updates" "PASS"
    else
      _au_msg=$(printf '%s, ' "${_au_bad[@]}")
      record "macos-auto-updates" "WARN" "${_au_msg%, } — run: make apply CHUNK=desktop (needs sudo)"
    fi
    unset _au _au_bad _au_key _au_have _au_msg
  fi
  _ulb_dir=/usr/local/bin  # where tailscaled install-system-daemon puts its copy
  _ts_prefix=$( (brew --prefix) 2>/dev/null || echo /opt/homebrew)
  # Intel: the Homebrew link is /usr/local/bin/tailscaled itself, and the role leaves the daemon alone
  _ts_have=false  # also off PATH, as in a bare launchd environment
  if command -v tailscale &>/dev/null || [[ -x "$_ts_prefix/bin/tailscale" ]]; then _ts_have=true; fi
  if [[ "$_ts_prefix" == /usr/local ]]; then record "tailscaled-daemon" "PASS" "n/a: Homebrew in /usr/local"
  elif ! $_ts_wanted; then  # installed or not, the role leaves the daemon alone (a hand install is not its)
    record "tailscaled-daemon" "PASS" "n/a: tailscale not in packages_brew"
  elif ! $_ts_have; then
    record "tailscaled-daemon" "FAIL" "tailscale not installed; the apply brews it, then installs its system daemon — run: make apply CHUNK=packages"
  elif launchctl print system/homebrew.mxcl.tailscale &>/dev/null; then record "tailscaled-daemon" "PASS"
  elif ! launchctl print system/com.tailscale.tailscaled &>/dev/null; then
    record "tailscaled-daemon" "FAIL" "tailscaled system daemon not installed — run: make apply CHUNK=packages (needs sudo)"
  # the packages role reinstalls the daemon when its copy differs from Homebrew's (after a brew upgrade)
  elif _ts_brew="$_ts_prefix/bin/tailscaled" && [[ ! -x "$_ts_brew" ]]; then
    record "tailscaled-daemon" "SKIP" "unknown: no Homebrew tailscaled to compare the system daemon with ($_ts_brew)"
  elif ! cmp -s "$_ulb_dir/tailscaled" "$_ts_brew"; then
    record "tailscaled-daemon" "FAIL" "the tailscaled system daemon is not Homebrew's current tailscaled — run: make apply CHUNK=packages (needs sudo)"
  else record "tailscaled-daemon" "PASS"; fi
  unset _ts_brew _ts_prefix _ts_have _ts_wanted
  # tailscaled install-system-daemon can leave a missing /usr/local/bin root-only (0700); the packages role adds go+rx
  _ulb=$(stat -c '%a' "$_ulb_dir" 2>/dev/null || stat -f '%Lp' "$_ulb_dir" 2>/dev/null || true)
  if [[ -d "$_ulb_dir" && ! "$_ulb" =~ ^[0-7]+$ ]]; then record "usr-local-bin" "SKIP" "unknown: no mode for $_ulb_dir"
  elif [[ -d "$_ulb_dir" ]] && (( (8#$_ulb & 8#055) != 8#055 )); then
    record "usr-local-bin" "FAIL" "$_ulb_dir is mode $_ulb, not readable and searchable by everyone — run: make apply CHUNK=packages (needs sudo)"
  else record "usr-local-bin" "PASS"; fi
  unset _ulb _ulb_dir
  # AeroSpace.app at the pinned version: the packages role replaces it without sudo when /Applications is writable
  # and the old copy is the user's, else with sudo (a root-owned copy, or /Applications not writable)
  _apps_dir=/Applications
  if [[ "$(printf '%s' "$_install_binaries_cfg" | tr '[:upper:]' '[:lower:]')" =~ ^(false|no|off|0)$ ]]; then
    record "macos-aerospace-app" "PASS" "packages_install_binaries is off"
  elif [[ -z "$_aerospace_want" ]]; then record "macos-aerospace-app" "SKIP" "unknown: no packages_aerospace_version found"
  else
    _as_have=$(plutil -extract CFBundleShortVersionString raw "$_apps_dir/AeroSpace.app/Contents/Info.plist" 2>/dev/null || true)
    _as_uid=$(stat -c '%u' "$_apps_dir/AeroSpace.app" 2>/dev/null || stat -f '%u' "$_apps_dir/AeroSpace.app" 2>/dev/null || true)
    # the role reinstalls both when either the app or ~/.local/bin/aerospace is not at the pin
    _as_msg=""
    [[ "$_as_have" == "$_aerospace_want" ]] || _as_msg="AeroSpace.app is ${_as_have:-missing}, not $_aerospace_want"
    if [[ -n "$_timeout_bin" ]]; then  # the CLI talks to the app's server: bound it
      _as_cli=$("$_timeout_bin" 5 "$HOME/.local/bin/aerospace" --version 2>&1 </dev/null || true)
      [[ "$_as_cli" == *"$_aerospace_want"* ]] ||
        _as_msg+="${_as_msg:+; }~/.local/bin/aerospace is not $_aerospace_want"
    fi
    if [[ -z "$_as_msg" && -z "$_timeout_bin" ]]; then
      record "macos-aerospace-app" "SKIP" "unknown: no timeout command to bound aerospace --version"
    elif [[ -z "$_as_msg" ]]; then record "macos-aerospace-app" "PASS"
    elif [[ "$_as_have" != "$_aerospace_want" ]] &&
      [[ ! -w "$_apps_dir" || ( -n "$_as_uid" && "$_as_uid" != "$(id -u)" ) ]]; then
      record "macos-aerospace-app" "FAIL" "$_as_msg, and replacing the app needs root — run: make apply CHUNK=packages (needs sudo)"
    else record "macos-aerospace-app" "FAIL" "$_as_msg — run: make apply CHUNK=packages NOSUDO=1"; fi
    unset _as_have _as_uid _as_cli _as_msg
  fi
  unset _apps_dir
fi

# Whether FILE holds every line of the Ansible TEMPLATE that has no Jinja: a check, without rendering it, that a
# root-owned file the play writes from TEMPLATE is the current one. Jinja tags and comments ({{ }}, {% %}, {# #}),
# also over several lines, are skipped, as are lines that are blank once trailing whitespace goes.
_tpl_static_lines_in() { # TEMPLATE FILE
  # Skips Jinja lines and multi-line {% %} {# #} {{ }} blocks; a block closes at the first }} or %}, so a nested
  # dict literal spanning lines would end it early (no template here has one)
  awk 'FNR == NR {
         l = $0; sub(/[ \t\r]+$/, "", l)
         if (open) { if (l ~ /[%#}]}/) open = 0; next }
         if (l ~ /\{[{%#]/ && l !~ /[%#}]}/) { open = 1; next }
         if (l == "" || l ~ /\{[{%#]/) next
         want[l] = 1; next
       }
       { l = $0; sub(/[ \t\r]+$/, "", l); delete want[l] }
       END { for (l in want) exit 1 }' "$1" "$2" 2>/dev/null
}

# macOS remote access: sshd only with the key-only, tailnet-only policy, mosh-server allowed through the
# app firewall, and Screen Sharing when turned on
if ! $IS_LINUX && [[ -z "$CONTAINER" ]]; then
  _alf=/usr/libexec/ApplicationFirewall/socketfilterfw _sshd_policy=/etc/ssh/sshd_config.d/000-laptop-setup.conf
  _sshd_config=/etc/ssh/sshd_config _sshd_hostkeys=/etc/ssh/ssh_host
  _sshd_plist=/Library/LaunchDaemons/com.laptop-setup.sshd.plist _tpl_dir="$SCRIPT_DIR/../roles/desktop/templates"
  _missing="" _rl_wait=false
  # sshd from our job (ssh_port) or from Remote Login (port 22): without the policy it takes passwords
  _rl_on=false
  launchctl print system/com.laptop-setup.sshd &>/dev/null && _rl_on=true
  launchctl print system/com.openssh.sshd &>/dev/null && _rl_on=true
  $_rl_on && [[ ! -f "$_sshd_policy" ]] && _missing+=" sshd-key-policy"
  # sshd keeps the first value it sees, so the policy must be read first: sshd_config includes the directory, the
  # policy sorts first there (sshd globs in C order) and nothing read before it allows passwords. sshd -T would say
  # for sure but needs root; these files are world-readable.
  if $_rl_on && [[ -f "$_sshd_policy" ]]; then
    _pw_yes='tolower($0) ~ /^[ \t]*(passwordauthentication|kbdinteractiveauthentication|challengeresponseauthentication)[ \t=]+yes/'
    awk 'tolower($0) ~ /^[ \t]*passwordauthentication[ \t=]+no([ \t#]|$)/ {f=1} END {exit !f}' "$_sshd_policy" ||
      _missing+=" sshd-key-policy(PasswordAuthentication-no)"
    # first Include of the policy's directory (a relative path is under sshd_config's directory)
    _incl=$(awk -v d="${_sshd_policy%/*}/" -v c="${_sshd_config%/*}/" \
      'tolower($1) == "include" { p = $2; if (p !~ /^\//) p = c p; if (index(p, d) == 1) { print NR; exit } }' \
      "$_sshd_config" 2>/dev/null || true)
    if [[ -z "$_incl" ]]; then _missing+=" sshd-key-policy(not-included-by-sshd_config)"
    else
      if awk -v n="$_incl" "NR < n && $_pw_yes {f=1} END {exit !f}" "$_sshd_config"; then
        _missing+=" sshd-password-auth(sshd_config)"
      fi
      _first=""
      while IFS= read -r _f; do
        [[ -n "$_first" ]] || _first=$_f
        [[ "$_f" != "$_sshd_policy" ]] || break
        if [[ -f "$_f" ]] && awk "$_pw_yes {f=1} END {exit !f}" "$_f"; then _missing+=" sshd-password-auth(${_f##*/})"; fi
      done < <(printf '%s\n' "${_sshd_policy%/*}"/* | LC_ALL=C sort)
      [[ "$_first" == "$_sshd_policy" ]] || _missing+=" sshd-key-policy-first(${_first##*/} sorts before it)"
    fi
  fi
  if $_macos_remote_login; then
    if [[ ! -s "$HOME/.ssh/authorized_keys" ]]; then _rl_wait=true
    elif ! launchctl print system/com.laptop-setup.sshd &>/dev/null; then _missing+=" sshd"
    else
      # what the desktop role's sshd block writes as root: host keys (ssh-keygen -A), and the policy and launchd job
      # with every line of their templates that holds no Jinja (the rest depends on variables; sshd -T needs root)
      for _hk in rsa ecdsa ed25519; do  # the role's ssh-keygen -A makes every missing type
        [[ -s "${_sshd_hostkeys}_${_hk}_key.pub" ]] || { _missing+=" sshd-host-keys"; break; }
      done
      for _tpl in sshd-macos.conf.j2:"$_sshd_policy" sshd-launchd.plist.j2:"$_sshd_plist"; do
        _tpl_src="$_tpl_dir/${_tpl%%:*}" _tpl_dst=${_tpl#*:}
        [[ -f "$_tpl_src" ]] || continue  # Molecule copies this script alone
        if [[ ! -f "$_tpl_dst" ]]; then _missing+=" ${_tpl_dst##*/}"; continue; fi
        _tpl_static_lines_in "$_tpl_src" "$_tpl_dst" || _missing+=" ${_tpl_dst##*/}(outdated)"
      done
    fi
    _alf_apps=$("$_alf" --listapps 2>/dev/null || true)  # read it whole: grep -q exiting early would SIGPIPE it
    _mosh=$(realpath "$( (brew --prefix) 2>/dev/null || echo /opt/homebrew)/bin/mosh-server" 2>/dev/null) &&
      ! grep -qF "$_mosh " <<<"$_alf_apps" && _missing+=" mosh-server-firewall"
    # the role removes entries for earlier Homebrew mosh versions (any Cellar mosh-server but the current one)
    awk -v cur="${_mosh:-}" '$2 == ":" && $3 ~ /\/Cellar\/mosh\/[^\/]+\/bin\/mosh-server$/ && $3 != cur {f=1} END {exit !f}' \
      <<<"$_alf_apps" && _missing+=" stale-mosh-server-firewall-entries"
  fi
  $_macos_screen_sharing && ! launchctl print system/com.apple.screensharing &>/dev/null && _missing+=" Screen-Sharing"
  # WARN in Molecule when that is all: GitHub's macOS runners have Remote Login on without our policy
  if [[ "$_missing" == " sshd-key-policy" && -n "${MOLECULE_PROJECT_DIRECTORY:-}" ]]; then
    record "macos-remote-access" "WARN" "Remote Login on without the key-only policy (CI runner) — run: make apply CHUNK=desktop (needs sudo)"
  elif [[ -n "$_missing" ]]; then record "macos-remote-access" "FAIL" "missing:$_missing — run: make apply CHUNK=desktop (needs sudo)"
  elif $_rl_wait; then
    record "macos-remote-access" "WARN" "sshd stays off until your SSH key is authorized — run: make apply CHUNK=ssh_authorized_keys, then make apply CHUNK=desktop"
  elif ! $_macos_remote_login && ! $_macos_screen_sharing; then record "macos-remote-access" "PASS" "remote access not managed (desktop_macos_always_on is off)"
  else record "macos-remote-access" "PASS"; fi
  unset _missing _rl_wait _rl_on _mosh _alf _alf_apps _sshd_policy _sshd_config _pw_yes _incl _first _f _tpl _tpl_src _tpl_dst
  unset _sshd_hostkeys _hk _sshd_plist _tpl_dir
fi

# macOS developer tools the ovnk projects need: unversioned python, autotools (OVS/OVN boot.sh), pkg-config,
# and GNU make (Apple make 3.81 lacks --output-sync)
if ! $IS_LINUX && [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  _brew=$( (brew --prefix) 2>/dev/null || { [[ "$(uname -m)" == arm64 ]] && echo /opt/homebrew || echo /usr/local; })
  _missing=""
  [[ -x "$_brew/opt/$_macos_python/libexec/bin/python" ]] || _missing+=" python($_macos_python)"
  for _t in autoreconf automake glibtoolize pkg-config; do [[ -x "$_brew/bin/$_t" ]] || _missing+=" $_t"; done
  [[ -x "$_brew/opt/make/libexec/gnubin/make" ]] || _missing+=" make(GNU)"
  if [[ -z "$_missing" ]]; then record "macos-dev-tools" "PASS"
  else record "macos-dev-tools" "FAIL" "missing:$_missing — run: make apply CHUNK=packages NOSUDO=1"; fi
  unset _brew _missing _t
fi

# macOS: zsh that reads no rc file but ~/.zshenv (ssh and mosh remote commands, launchd jobs) gets the managed PATH,
# and launchd's environment (GUI apps, launchd jobs) points at the managed ssh-agent socket
if ! $IS_LINUX && [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  _brew=$( (brew --prefix) 2>/dev/null || { [[ "$(uname -m)" == arm64 ]] && echo /opt/homebrew || echo /usr/local; })
  _zpath=$(env -i HOME="$HOME" PATH=/usr/bin:/bin:/usr/sbin:/sbin zsh -c 'print -r -- "$PATH"' 2>/dev/null || true)
  _missing=""
  _first() { local p=":$_zpath:"; [[ "${p%%:"$2":*}:" == *":$1:"* ]]; }  # $1 is on the PATH, ahead of $2
  _first "$_brew/bin" /usr/bin || _missing+=" $_brew/bin"
  _first "$HOME/.local/bin" /usr/bin || _missing+=" ~/.local/bin"
  if $_macos_gnu_tools && [[ -d "$_brew/opt/coreutils/libexec/gnubin" ]]; then
    _first "$_brew/opt/coreutils/libexec/gnubin" /bin || _missing+=" coreutils-gnubin"
  fi
  if [[ -z "$_missing" ]]; then record "macos-zshenv-path" "PASS"
  else record "macos-zshenv-path" "FAIL" "non-interactive zsh PATH lacks (or puts after the system dirs):$_missing — run: make apply CHUNK=dotfiles"; fi
  _sock=$(launchctl getenv SSH_AUTH_SOCK 2>/dev/null || true)
  # The play sets that variable itself, so it says nothing about the agent: ssh-add -l exits 2 only when no agent
  # answers on the socket (1: no keys yet, which is normal). Bounded like ssh-agent-key below: a stalled agent must
  # not hang the run, and a timeout counts as no answer.
  _agent_rc=0
  if command -v ssh-add >/dev/null 2>&1; then
    SSH_AUTH_SOCK="$HOME/.ssh/ssh-agent.socket" ${_timeout_bin:+"$_timeout_bin" 10} ssh-add -l >/dev/null 2>&1 \
      || _agent_rc=$?
    [[ $_agent_rc -eq 124 ]] && _agent_rc=2
  fi
  # WARN in Molecule: a CI runner's launchd session is not a login session
  _sev=$([[ -n "${MOLECULE_PROJECT_DIRECTORY:-}" ]] && echo WARN || echo FAIL)
  if [[ "$_sock" != "$HOME/.ssh/ssh-agent.socket" ]]; then
    record "macos-launchd-ssh-auth-sock" "$_sev" "launchd SSH_AUTH_SOCK is ${_sock:-unset}, not ~/.ssh/ssh-agent.socket, so GUI apps and launchd jobs miss the agent — run: make apply CHUNK=dotfiles"
  elif [[ $_agent_rc -eq 2 ]]; then
    record "macos-launchd-ssh-auth-sock" "$_sev" "no ssh-agent answers on ~/.ssh/ssh-agent.socket (launchctl list | grep ssh-agent shows whether its job runs) — run: make apply CHUNK=dotfiles"
  else record "macos-launchd-ssh-auth-sock" "PASS"; fi
  unset _brew _zpath _missing _sock _agent_rc _sev
  unset -f _first
  # Every other LaunchAgent of ours starts at login through this one (roles/common/tasks/launchd-setup.yml)
  _dir="$HOME/.local/share/laptop-setup/launchd"
  if [[ ! -f "$HOME/Library/LaunchAgents/com.laptop-setup.launcher.plist" || ! -x "$HOME/.local/bin/laptop-launchd-load" || ! -d "$_dir" ]]; then
    record "macos-launcher" "FAIL" "the job that starts our LaunchAgents at login is not installed — run: make apply CHUNK=dotfiles"
  elif [[ -n "$(find "$_dir" -maxdepth 0 \( -perm -020 -o -perm -002 \))" ]]; then
    record "macos-launcher" "FAIL" "others can write to $_dir, whose jobs start at login — run: make apply CHUNK=dotfiles"
  elif launchctl print-disabled "gui/$(id -u)" 2>/dev/null | grep -Eq '"com\.laptop-setup\.launcher" => (disabled|true)'; then
    record "macos-launcher" "FAIL" "com.laptop-setup.launcher is disabled, so none of our LaunchAgents starts at the next login — run: launchctl enable gui/$(id -u)/com.laptop-setup.launcher"
  else record "macos-launcher" "PASS"; fi
  # The launcher's failure at login is silent: name each job that is neither loaded nor disabled
  _unloaded=0
  _disabled=$(launchctl print-disabled "gui/$(id -u)" 2>/dev/null || true)
  for _plist in "$_dir"/*.plist; do
    [[ -f "$_plist" ]] || continue
    _label=${_plist##*/} _label=${_label%.plist}
    case $_disabled in *"\"$_label\" => disabled"* | *"\"$_label\" => true"*) continue ;; esac
    # some jobs of a run without a graphical login are in user/<uid>
    launchctl print "gui/$(id -u)/$_label" &>/dev/null || launchctl print "user/$(id -u)/$_label" &>/dev/null || {
      _unloaded=1
      record "macos-launcher-jobs" "WARN" "$_label is not loaded — see ~/.local/state/log/launchd-launcher.log, or run: launchctl bootstrap gui/$(id -u) $_plist"
    }
  done
  [[ $_unloaded -ne 0 ]] || record "macos-launcher-jobs" "PASS"
  unset _dir _unloaded _disabled _plist _label
  # GUI apps and launchd jobs get launchd's PATH, which the dotfiles LaunchAgent sets to what ~/.zshenv builds
  if $_launchd_gnu; then _want=$(env -i HOME="$HOME" PATH=/usr/bin:/bin:/usr/sbin:/sbin zsh -c 'print -r -- $PATH' 2>/dev/null || true)
  else _want=$(env -i HOME="$HOME" PATH=/usr/bin:/bin:/usr/sbin:/sbin zsh -c 'print -r -- ${(j.:.)path:#*/libexec/gnubin}' 2>/dev/null || true); fi
  _have=$(launchctl getenv PATH 2>/dev/null || true)
  if [[ -n "$_want" && "$_have" == "$_want" ]]; then record "macos-launchd-path" "PASS"
  else record "macos-launchd-path" "$([[ -n "${MOLECULE_PROJECT_DIRECTORY:-}" ]] && echo WARN || echo FAIL)" "launchd PATH is not the ~/.zshenv PATH, so GUI apps (the Claude desktop app's shells too) miss Homebrew and the GNU tools, or a later packages run added Homebrew dirs — run: make apply CHUNK=dotfiles, then restart those apps"; fi
  unset _want _have
fi

# macOS: the AeroSpace config is the managed one (the desktop chunk replaces seeded or hand-edited copies), and AeroSpace,
# when it is the window manager, is running (the desktop chunk starts it, start-at-login keeps it)
if ! $IS_LINUX && [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  _aerospace_conf="$HOME/.config/aerospace/aerospace.toml"
  if [[ ! -f "$_aerospace_conf" ]]; then record "aerospace-config" "FAIL" "$_aerospace_conf missing — run: make apply CHUNK=desktop NOSUDO=1"
  elif ! grep -q 'Ansible managed' "$_aerospace_conf"; then
    record "aerospace-config" "FAIL" "$_aerospace_conf is a seeded or hand-written copy, so template updates miss it — run: make apply CHUNK=desktop NOSUDO=1 (keeps it as aerospace.toml.<timestamp>~)"
  else record "aerospace-config" "PASS"; fi
  unset _aerospace_conf
  if [[ "$_desktop_env" != aerospace ]]; then record "aerospace-running" "PASS" "AeroSpace is not the window manager (desktop_environment)"
  elif pgrep -x AeroSpace &>/dev/null; then record "aerospace-running" "PASS"
  # WARN in Molecule: a CI runner has no login session to tile
  else record "aerospace-running" "$([[ -n "${MOLECULE_PROJECT_DIRECTORY:-}" ]] && echo WARN || echo FAIL)" "AeroSpace is not running — run: make apply CHUNK=desktop NOSUDO=1 (or open -a AeroSpace)"; fi
fi

# macOS: Alt-Ctrl-L calls a private lock function and would fail silently if a release dropped it: bind it, never call it
if ! $IS_LINUX && [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY && [[ "$_desktop_env" == aerospace ]]; then
  if osascript -l JavaScript -e '$.NSBundle.bundleWithPath("/System/Library/PrivateFrameworks/login.framework").load; ObjC.bindFunction("SACLockScreenImmediate", ["void", []])' &>/dev/null </dev/null; then
    record "macos-lock-key" "PASS"
  else record "macos-lock-key" "FAIL" "the screen lock call behind Alt-Ctrl-L is gone: lock from the Apple menu and fix aerospace.toml.j2"; fi
fi

# macOS: the bar (SketchyBar) and the focus border (JankyBorders) run from their LaunchAgents when AeroSpace is the window
# manager, unless config.yml turns them off (desktop_macos_bar / desktop_macos_borders: false)
if ! $IS_LINUX && [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  # Prints off, PASS, or FAIL (WARN in Molecule: a CI runner has no login session for LaunchAgents)
  _macos_agent_state() { # process toggle_value (read from config.yml at the top)
    # off by config, or never built (packages_install_binaries: false skips the source builds)
    local on bins
    on=$(printf %s "$2" | tr "[:upper:]" "[:lower:]") bins=$(printf %s "$_install_binaries_cfg" | tr "[:upper:]" "[:lower:]")
    if [[ "$_desktop_env" != aerospace || "$on" =~ ^(false|no|off|0)$ || "$bins" =~ ^(false|no|off|0)$ ]]; then echo off
    elif pgrep -x "$1" &>/dev/null; then echo PASS
    elif [[ -n "${MOLECULE_PROJECT_DIRECTORY:-}" ]]; then echo WARN
    else echo FAIL; fi
  }
  _fix="run: make apply CHUNK=packages, then make apply CHUNK=desktop NOSUDO=1"
  _state=$(_macos_agent_state sketchybar "$_macos_bar_cfg")
  case $_state in
    off) record "macos-sketchybar" "PASS" "off (desktop_environment, desktop_macos_bar or packages_install_binaries)" ;;
    PASS) record "macos-sketchybar" "PASS" ;;
    *) record "macos-sketchybar" "$_state" "SketchyBar is not running — $_fix (log: ~/.local/state/log/sketchybar.log)" ;;
  esac
  _state=$(_macos_agent_state borders "$_macos_borders_cfg")
  case $_state in
    off) record "macos-borders" "PASS" "off (desktop_environment, desktop_macos_borders or packages_install_binaries)" ;;
    PASS) record "macos-borders" "PASS" ;;
    *) record "macos-borders" "$_state" "JankyBorders is not running — $_fix (log: ~/.local/state/log/borders.log)" ;;
  esac
  # our desktop widgets follow the bar's toggle unless set
  # built by this role: packages_install_binaries does not matter
  _state=$(_install_binaries_cfg='' _macos_agent_state desktop-widgets "${_macos_widgets_cfg:-$_macos_bar_cfg}")
  case $_state in
    off) record "macos-widgets" "PASS" "off (desktop_environment or desktop_macos_widgets)" ;;
    PASS) record "macos-widgets" "PASS" ;;
    *) record "macos-widgets" "$_state" "the desktop widgets are not running — run: make apply CHUNK=desktop NOSUDO=1 (log: ~/.local/state/log/desktop-widgets.log)" ;;
  esac
  unset -f _macos_agent_state
  # The agent-layout daemon: off by config.yml, or by the deployed agent-layout config (open_started, Terminal.app)
  _layout_json="$HOME/.config/agent-layout/config.json"
  if [[ "$_desktop_env" != aerospace || "$(printf %s "$_macos_layout_cfg" | tr '[:upper:]' '[:lower:]')" =~ ^(false|no|off|0)$ ]] \
    || grep -qE '"open_started": *false|"terminal": *"terminal"' "$_layout_json" 2>/dev/null; then
    record "macos-agent-layout" "PASS" "off (desktop_environment, desktop_agent_layout_enabled, open_started or terminal)"
  elif pgrep -f 'bin/agent-layout daemon' &>/dev/null; then record "macos-agent-layout" "PASS"
  else
    record "macos-agent-layout" "$([[ -n "${MOLECULE_PROJECT_DIRECTORY:-}" ]] && echo WARN || echo FAIL)" \
      "the agent-layout daemon is not running — run: make apply CHUNK=desktop NOSUDO=1 (logs: ~/.local/state/agent-layout/agent-layout.log, ~/.local/state/log/agent-layout.log)"
  fi
  unset _fix _state _macos_bar_cfg _macos_borders_cfg _macos_widgets_cfg _install_binaries_cfg _macos_layout_cfg _layout_json
fi

# macOS: containers run in the podman machine VM, which the containers chunk creates and starts at login
if ! $IS_LINUX && [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  if ! $_podman_machine; then record "podman-machine" "PASS" "containers_macos_machine_enabled is off"
  elif ! command -v podman &>/dev/null; then record "podman-machine" "FAIL" "podman not installed — run: make apply CHUNK=packages"
  elif [[ "$(podman machine inspect --format '{{.State}}' "$_podman_machine_name" 2>/dev/null)" != running ]]; then
    # WARN in Molecule: CI runners cannot run the VM
    # the default containers_macos_machine_hold_file
    if [[ -e "$HOME/.local/state/podman-machine.hold" ]]; then record "podman-machine" "WARN" "podman machine stopped and on hold (rm ~/.local/state/podman-machine.hold to let the launch agent start it)"
    else record "podman-machine" "$([[ -n "${MOLECULE_PROJECT_DIRECTORY:-}" ]] && echo WARN || echo FAIL)" "podman machine not running — run: make apply CHUNK=containers (or podman machine start)"; fi
  elif podman info &>/dev/null; then record "podman-machine" "PASS"
  else record "podman-machine" "FAIL" "podman machine running but unreachable — check ~/.local/state/log/podman-machine.log"; fi
  if ! $_podman_machine; then record "docker-shim" "PASS" "containers_macos_machine_enabled is off"
  elif ! $_docker_shim; then record "docker-shim" "PASS" "containers_macos_docker_shim is off"
  elif grep -qF "Managed by laptop-setup (containers chunk)" "$HOME/.local/bin/docker" 2>/dev/null; then
    # our shim: docker works only if the podman it runs does
    _shim_target=$(sed -n 's/^exec "\(.*\)" "\$@"$/\1/p' "$HOME/.local/bin/docker")
    if [[ -n "$_shim_target" && -x "$_shim_target" ]]; then record "docker-shim" "PASS"
    else record "docker-shim" "FAIL" "the docker shim runs ${_shim_target:-an unknown command}, which is not executable — run: make apply CHUNK=packages, then make apply CHUNK=containers"; fi
    unset _shim_target
  elif [[ -x "$HOME/.local/bin/docker" || -x "$(command -v docker 2>/dev/null)" ]]; then record "docker-shim" "PASS"
  # WARN in Molecule: CI turns the machine off (molecule vars), so the play rightly installs no shim
  else record "docker-shim" "$([[ -n "${MOLECULE_PROJECT_DIRECTORY:-}" ]] && echo WARN || echo FAIL)" "no docker command — run: make apply CHUNK=containers"; fi
  # Root in the machine logged in to each vault registry (a secret task: a NOKEY run leaves it). Any login counts: the
  # wanted username is in the vault. No agent socket, as in the role, so nothing can ask for a key touch.
  if ! $_podman_machine; then record "podman-machine-registry-login" "PASS" "containers_macos_machine_enabled is off"
  elif [[ -z "$_pm_registries" ]]; then record "podman-machine-registry-login" "PASS" "no registries (containers_macos_machine_registries)"
  elif [[ -z "$_timeout_bin" ]]; then  # a wedged VM must not hang make owner-todo
    record "podman-machine-registry-login" "SKIP" "unknown: no timeout command to bound podman machine ssh"
  elif ! command -v podman &>/dev/null || [[ "$("$_timeout_bin" 10 podman machine inspect --format '{{.State}}' \
    "$_podman_machine_name" 2>/dev/null)" != running ]]; then
    record "podman-machine-registry-login" "SKIP" "unknown: the podman machine is not running"
  else
    _pmr_out=() _pmr_unknown=""
    while IFS= read -r _pmr_reg; do
      [[ "$_pmr_reg" =~ ^[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._/-]+)?$ ]] || continue
      _pmr_rc=0
      _pmr_said=$(SSH_AUTH_SOCK="" "$_timeout_bin" 10 podman machine ssh "$_podman_machine_name" \
        "sudo podman login --authfile /root/.config/containers/auth.json --get-login $_pmr_reg" </dev/null 2>&1) ||
        _pmr_rc=$?
      # podman exits 125 for any of its errors: only "not logged into" says so; anything else cannot tell
      if [[ $_pmr_rc -eq 0 ]]; then :
      elif [[ $_pmr_rc -eq 125 && "$_pmr_said" == *"not logged into"* ]]; then _pmr_out+=("$_pmr_reg")
      else _pmr_unknown+=" $_pmr_reg(rc=$_pmr_rc)"; fi
    done <<<"$_pm_registries"
    if (( ${#_pmr_out[@]} > 0 )); then
      record "podman-machine-registry-login" "FAIL" "root in the podman machine is not logged in to ${_pmr_out[*]} — run: make apply CHUNK=containers (needs the YubiKey; a registry with no vault token: relogin)"
    elif [[ -n "$_pmr_unknown" ]]; then
      record "podman-machine-registry-login" "SKIP" "unknown: podman machine ssh could not tell for$_pmr_unknown"
    else record "podman-machine-registry-login" "PASS"; fi
    unset _pmr_out _pmr_unknown _pmr_reg _pmr_rc _pmr_said
  fi
fi

# ssh-agent has a FIDO2 sk-ssh-ed25519 key loaded (use -L for full pubkey: -l shows ED25519-SK not sk-ssh-ed25519)
_ssh_add_rc=0
# a stalled agent socket must not hang the whole run: bound the call when a timeout tool exists
if [[ -n "$_timeout_bin" ]]; then _ssh_add_out=$("$_timeout_bin" 10 ssh-add -L 2>/dev/null) || _ssh_add_rc=$?
else _ssh_add_out=$(ssh-add -L 2>/dev/null) || _ssh_add_rc=$?; fi
[[ "$_ssh_add_rc" -eq 124 ]] && _ssh_add_rc=2  # timed out: treat as unreachable agent
# match the key-type field, not the free-text comment
if printf '%s\n' "$_ssh_add_out" | grep -q '^sk-ssh-ed25519@openssh.com '; then record "ssh-agent-key" "PASS"
elif [[ "$_ssh_add_rc" -eq 2 ]]; then
  record "ssh-agent-key" "WARN" "ssh-agent socket unreachable (SSH_AUTH_SOCK=${SSH_AUTH_SOCK:-<unset>} — log out and back in)"
elif [[ "$_ssh_add_rc" -eq 1 ]]; then
  record "ssh-agent-key" "WARN" "no keys loaded in ssh-agent (normal after login: AddKeysToAgent loads the key on its first use)"
else record "ssh-agent-key" "WARN" "key loaded but not sk-ssh-ed25519 type"; fi

# The user D-Bus broker exits on EMFILE, ending the desktop session: the dotfiles drop-in raises its limit. Read the
# running broker's limit: with linger it outlives logouts, so the drop-in applies from its next start (reboot).
_dbus_unit=${SMOKE_DBUS_BROKER_UNIT:-/usr/lib/systemd/user/dbus-broker.service}
if $IS_LINUX && [[ -f "$_dbus_unit" ]]; then
  _dbus_pid=$(systemctl --user show dbus-broker.service -p MainPID --value 2>/dev/null || true)
  _dbus_nofile=""
  [[ "$_dbus_pid" =~ ^[1-9][0-9]*$ ]] &&
    _dbus_nofile=$(awk '/^Max open files/ {print $4}' "/proc/$_dbus_pid/limits" 2>/dev/null || true)
  if [[ ! -f "$HOME/.config/systemd/user/dbus-broker.service.d/50-nofile.conf" ]]; then
    record "dbus-broker-nofile" "WARN" "no open-file drop-in for the user D-Bus broker — run: make dotfiles"
  elif [[ "$_dbus_nofile" =~ ^[0-9]+$ ]] && (( _dbus_nofile >= 65536 )); then record "dbus-broker-nofile" "PASS"
  else record "dbus-broker-nofile" "WARN" "the running user D-Bus broker's open-file limit is ${_dbus_nofile:-unknown}; the drop-in applies from its next start (reboot)"; fi
  unset _dbus_pid _dbus_nofile
fi
unset _dbus_unit

# LUKS discard protection (Linux only — mitigates SSD wear-pattern fingerprinting attacks)
if $IS_LINUX; then
  if ! grep -qE 'rd\.luks\.options=[^[:space:]]*discard|rd\.luks\.allow-discards' /proc/cmdline 2>/dev/null; then
    record "luks-discard-protection" "PASS"
  elif $_luks_discards; then
    record "luks-discard-protection" "PASS" "discard enabled on purpose (system_luks_discards_enabled: true)"
  else
    record "luks-discard-protection" "WARN" "LUKS discard enabled (rd.luks.options=discard or rd.luks.allow-discards in kernel cmdline) — SSD wear-patterns may leak plaintext locations"
  fi
fi

# --- Editor checks ---
if command -v vim &>/dev/null; then record "vim-binary" "PASS"
elif $IS_LINUX; then record "vim-binary" "FAIL" "vim not found — run: make packages"
else record "vim-binary" "WARN" "vim not found (macOS: system or brew)"; fi

# --- pipx tools (yamllint, ansible-lint — installed by packages role via pipx) ---
for tool in yamllint ansible-lint; do
  if command -v "$tool" &>/dev/null; then
    if exec_cmd "$tool" --version &>/dev/null; then
      record "pipx-$tool" "PASS"
    else
      record "pipx-$tool" "FAIL" "$tool present but --version failed"
    fi
  else
    record "pipx-$tool" "WARN" "$tool not installed (pipx install may have failed — run: make packages; RHEL 9: pipx needs EPEL)"
  fi
done

# --- Scripts an earlier setup left in ~/.local/bin whose #! interpreter is gone (a removed Python or Homebrew): first on
# PATH, each one shadows the working tool of the same name ---
_dead_scripts=""
for _script in "$HOME"/.local/bin/*; do
  [[ -f "$_script" && -x "$_script" ]] || continue
  _first=""
  { IFS= read -r -n 256 _first; } < "$_script" 2>/dev/null || true
  [[ $_first == '#!/'* ]] || continue
  read -r _interp _ <<< "${_first#\#!}" # the interpreter ends at a space or a tab
  [[ -e "$_interp" ]] || _dead_scripts+="${_script##*/} "
done
if [[ -z "$_dead_scripts" ]]; then record "local-bin-interpreters" "PASS"
else record "local-bin-interpreters" "WARN" "interpreter missing for ~/.local/bin/{${_dead_scripts% }} (it shadows the managed tool): remove each, or pipx install --force <tool>"; fi
unset _dead_scripts _script _first _interp

# --- Dotfiles checks ---
for f in .zshrc .bashrc; do
  if [[ ! -f "$HOME/$f" ]]; then record "dotfile-$f" "FAIL" "not deployed — run: make dotfiles"
  elif ! grep -qE 'Ansible managed|Seeded by Ansible' "$HOME/$f"; then record "dotfile-$f" "FAIL" "$f present but not Ansible-managed — inspect and re-run: make dotfiles"
  else record "dotfile-$f" "PASS"; fi
done
_tmux_conf="$HOME/.config/tmux/tmux.conf"
if [[ ! -f "$_tmux_conf" ]]; then record "dotfile-.config/tmux/tmux.conf" "FAIL" "not deployed — run: make dotfiles"
elif ! grep -q 'Ansible managed' "$_tmux_conf"; then record "dotfile-.config/tmux/tmux.conf" "FAIL" "$_tmux_conf present but not Ansible-managed — inspect and re-run: make dotfiles"
else record "dotfile-.config/tmux/tmux.conf" "PASS"; fi
unset _tmux_conf
# .vimrc and the ripgrep config are seed-only: users edit away the marker, so check existence only
if [[ -f "$HOME/.vimrc" ]]; then record "dotfile-.vimrc" "PASS"
else record "dotfile-.vimrc" "FAIL" "not deployed — run: make dotfiles"; fi
_gc="$HOME/.config/git/config"
if [[ ! -f "$_gc" ]]; then record "dotfile-gitconfig" "FAIL" "missing — run: make dotfiles"
elif ! grep -q 'Ansible managed' "$_gc"; then record "dotfile-gitconfig" "FAIL" "present but not Ansible-managed (manually overwritten?) — inspect and re-run: make dotfiles"
else
  # Signing is switched on here, but its key file is deployed by ssh_client: until it exists every commit fails.
  _sk=$(git config --file "$_gc" --get user.signingkey 2>/dev/null || true)
  case "$_sk" in \~/*) _sk="$HOME/${_sk#\~/}" ;; esac
  if [[ -n "$_sk" && ! -e "$_sk" ]]; then record "dotfile-gitconfig" "FAIL" "signing key file $_sk is missing, so every commit fails; run: make apply CHUNK=ssh_client"
  else record "dotfile-gitconfig" "PASS"; fi
  unset _sk
fi
# macOS: git mergetool and difftool open vimdiff (meld is Linux-only), and vim is installed
if ! $IS_LINUX && [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  _git_tools="$(git config --file "$_gc" --get merge.tool 2>/dev/null || true) $(git config --file "$_gc" --get diff.tool 2>/dev/null || true)"
  if [[ "$_git_tools" != "vimdiff vimdiff" ]]; then record "macos-git-difftool" "FAIL" "merge.tool and diff.tool are '$_git_tools', not vimdiff — run: make apply CHUNK=dotfiles"
  elif ! command -v vim &>/dev/null; then record "macos-git-difftool" "FAIL" "vim not found — run: make apply CHUNK=packages"
  else record "macos-git-difftool" "PASS"; fi
  unset _git_tools
fi
if [[ -f "$HOME/.gitconfig" ]]; then record "legacy-gitconfig" "FAIL" "$HOME/.gitconfig shadows the managed ~/.config/git/config: merge anything you need into it, then move this file aside (mv ~/.gitconfig ~/.gitconfig.bak)"; else record "legacy-gitconfig" "PASS"; fi
# git identity must be set to non-placeholder values
_git_name=$(git config --global user.name 2>/dev/null || echo "")
_git_email=$(git config --global user.email 2>/dev/null || echo "")
if [[ -z "$_git_name" || "$_git_name" == "CHANGE_ME" ]]; then record "git-user-name" "FAIL" "git user.name='$_git_name' — set dotfiles_user_name in config.yml and re-run: make dotfiles"
else record "git-user-name" "PASS"; fi
if [[ -z "$_git_email" || "$_git_email" == "CHANGE_ME" ]]; then record "git-user-email" "FAIL" "git user.email='$_git_email' — set dotfiles_user_email_work/personal in config.yml and re-run: make dotfiles"
else record "git-user-email" "PASS"; fi
unset _git_name _git_email
# GitHub token guard: gh's token only for the owner's repos. `gh auth login` (answering yes to "Authenticate Git with
# your GitHub credentials?"), `gh auth setup-git` or any other github.com credential helper defeats it. Ask git for
# credentials for an upstream URL with a stub gh first on PATH: any password at all means a helper leaks (the
# output is matched, never printed).
if [[ -f "$_gc" ]] && grep -q 'Ansible managed' "$_gc"; then
  if [[ ! -x "$HOME/.config/git/gh-credential" || ! -x "$HOME/.config/git/template/hooks/pre-push" ]]; then
    record "git-token-guard" "FAIL" "the credential helper or the global pre-push hook is missing; run: make dotfiles"
  else
    _tg_dir=$(mktemp -d)
    printf '#!/bin/sh\ncat >/dev/null\nprintf "username=x\\npassword=smoke-sentinel\\n"\n' > "$_tg_dir/gh"
    chmod 0700 "$_tg_dir/gh"
    _tg_rc=0
    # 0: a helper handed over a token, 1: none, 124: timed out (pipefail would report grep's status: read PIPESTATUS)
    (cd "$_tg_dir" || exit 2; set +e +o pipefail
     printf 'url=https://github.com/torvalds/linux.git\n\n' \
       | env -u GIT_ASKPASS -u SSH_ASKPASS PATH="$_tg_dir:$PATH" GIT_TERMINAL_PROMPT=0 \
         ${_timeout_bin:+"$_timeout_bin" 20} git credential fill 2>/dev/null | grep -q '^password='
     _s=("${PIPESTATUS[@]}"); [[ ${_s[2]} -eq 0 ]] && exit 0; [[ ${_s[1]} -eq 124 ]] && exit 124; exit 1) || _tg_rc=$?
    if [[ $_tg_rc -eq 0 ]]; then
      record "git-token-guard" "FAIL" "a git credential helper hands a token to upstream GitHub repos (gh auth setup-git or a [credential] helper in ~/.config/git/config or ~/.gitconfig); run: make dotfiles, and answer No to gh's git question"
    elif [[ $_tg_rc -eq 1 ]]; then record "git-token-guard" "PASS"
    else record "git-token-guard" "WARN" "git credential fill timed out or could not run; the guard could not be checked"; fi
    rm -rf "$_tg_dir"
    unset _tg_dir _tg_rc
  fi
fi
unset _gc _timeout_bin
# git identity files and includeIf routing
_gc_work="$HOME/.config/git/config-work"
_gc_personal="$HOME/.config/git/config-personal"
if [[ ! -f "$_gc_work" ]]; then record "dotfile-gitconfig-work" "WARN" "$HOME/.config/git/config-work missing — work identity not deployed; run: make dotfiles"
elif ! grep -q 'Ansible managed' "$_gc_work"; then record "dotfile-gitconfig-work" "WARN" "config-work present but not Ansible-managed — manual overwrite?"
else record "dotfile-gitconfig-work" "PASS"; fi
if [[ ! -f "$_gc_personal" ]]; then record "dotfile-gitconfig-personal" "WARN" "$HOME/.config/git/config-personal missing — personal identity not deployed; run: make dotfiles"
elif ! grep -q 'Ansible managed' "$_gc_personal"; then record "dotfile-gitconfig-personal" "WARN" "config-personal present but not Ansible-managed — manual overwrite?"
else record "dotfile-gitconfig-personal" "PASS"; fi
if [[ "$profile" == "work" ]]; then
  if ! grep -q 'config-work' "$HOME/.config/git/config" 2>/dev/null; then
    record "gitconfig-includeif" "WARN" "no work-directory routing configured; set dotfiles_work_src_dirs to route selected repositories to the work identity"
  else record "gitconfig-includeif" "PASS"; fi
else record "gitconfig-includeif" "SKIP" "not applicable on personal profile"; fi
unset _gc_work _gc_personal

# global gitignore — also referenced via core.excludesfile in gitconfig.j2 (belt-and-suspenders: XDG path is read automatically, explicit setting survives non-XDG git invocations)
_gi="$HOME/.config/git/ignore"
if grep -q "Ansible managed" "$_gi" 2>/dev/null; then record "dotfile-git-ignore" "PASS"
else record "dotfile-git-ignore" "FAIL" "not deployed or not Ansible-managed: $_gi"; fi
unset _gi

# ripgreprc (loaded via RIPGREP_CONFIG_PATH in zshrc)
_rg="$HOME/.config/ripgrep/config"
if [[ -f "$_rg" ]]; then record "dotfile-ripgreprc" "PASS"
else record "dotfile-ripgreprc" "FAIL" "not deployed: $_rg"; fi
unset _rg

# alacritty config (deployed for every desktop; checked only where sway or i3 is installed)
_alc="$HOME/.config/alacritty/alacritty.toml"
if [[ "$_desktop_terminal" == "alacritty" ]] && { command -v sway &>/dev/null || command -v i3 &>/dev/null; }; then
  if [[ ! -f "$_alc" ]]; then record "dotfile-alacritty" "FAIL" "not deployed — run: make apply CHUNK=desktop"
  elif ! grep -q 'Ansible managed' "$_alc"; then record "dotfile-alacritty" "WARN" "$_alc present but not Ansible-managed"
  else
    record "dotfile-alacritty" "PASS"
    if ! grep -q 'xterm-256color' "$_alc"; then record "dotfile-alacritty-term" "WARN" "TERM=xterm-256color not set in $_alc — SSH into remote hosts may fail"; fi
  fi
fi
unset _alc

# i3-specific tool checks (only on i3 desktop machines)
if command -v i3 &>/dev/null; then
  for _i3t in \
    'playerctl:playerctl not installed — XF86Audio media keys non-functional in i3 (run: make apply CHUNK=desktop)' \
    'clipit:clipit not installed — clipboard contents lost on app close in i3 (run: make apply CHUNK=desktop)' \
    'wpctl:wpctl not installed — XF86AudioRaiseVolume/LowerVolume/Mute keybindings non-functional (run: make apply CHUNK=desktop)'; do
    _i3t_name="${_i3t%%:*}"; _i3t_msg="${_i3t#*:}"
    if command -v "$_i3t_name" &>/dev/null; then record "i3-${_i3t_name}" 'PASS'
    else record "i3-${_i3t_name}" 'FAIL' "$_i3t_msg"; fi
  done
fi
if command -v sway &>/dev/null || command -v i3 &>/dev/null; then
  if command -v meld &>/dev/null; then record "meld" "PASS"
  else record "meld" "WARN" "meld not installed — graphical diff/merge tool absent (run: make apply CHUNK=desktop)"; fi
fi

# GTK theme config (only on Sway desktop — no GNOME settings daemon)
if command -v sway &>/dev/null; then
  _gtk3="$HOME/.config/gtk-3.0/settings.ini"
  if [[ ! -f "$_gtk3" ]]; then record "gtk-3-settings" "WARN" "GTK 3.0 settings.ini not deployed — GTK apps use system default theme in Sway"
  elif ! grep -q 'Ansible managed' "$_gtk3"; then record "gtk-3-settings" "WARN" "$_gtk3 present but not Ansible-managed"
  else record "gtk-3-settings" "PASS"; fi
  unset _gtk3
  # Sway also uses wpctl for audio keybindings (same as i3)
  if command -v wpctl &>/dev/null; then record "sway-wpctl" "PASS"
  else record "sway-wpctl" "FAIL" "wpctl not installed — XF86AudioRaiseVolume/LowerVolume/Mute keybindings non-functional in Sway (run: make apply CHUNK=desktop)"; fi

  # TrackPoint device ID validation (prevents silent scroll failure after device ID changes)
  if [[ -n "$_trackpoint_id" ]]; then
    # Extract device name from vendor:product:Name format (e.g., "2:10:TPPS/2_Elan_TrackPoint" → "TPPS/2_Elan_TrackPoint")
    # sway ids use '_' for the spaces in the kernel name ("TPPS/2 Elan TrackPoint" in /proc)
    _tp_name="${_trackpoint_id##*:}"
    _tp_name="${_tp_name//_/ }"
    _tp_found=false
    if [[ -r /proc/bus/input/devices ]]; then
      # Check if TrackPoint device exists in /proc/bus/input/devices
      if [[ -n "$_tp_name" ]] && grep -F 'Name=' /proc/bus/input/devices 2>/dev/null | grep -qF "$_tp_name"; then
        _tp_found=true
      fi
    fi
    if $_tp_found; then
      record "sway-trackpoint-device" "PASS"
    else
      # Get actual TrackPoint devices from system for remediation guidance
      _tp_actual=$(grep -E 'Name=.*(TrackPoint|Pointing Stick)' /proc/bus/input/devices 2>/dev/null | sed 's/.*Name="\([^"]*\)".*/\1/' | head -1 || true)
      if [[ -n "$_tp_actual" ]]; then
        record "sway-trackpoint-device" "WARN" "Configured device '$_tp_name' not found. Actual: '$_tp_actual'. Update desktop_sway_trackpoint_id in config.yml and run: make apply CHUNK=desktop"
      else
        record "sway-trackpoint-device" "WARN" "Configured device '$_tp_name' not found and no TrackPoint detected in /proc/bus/input/devices. Verify device or remove desktop_sway_trackpoint_id from config.yml."
      fi
    fi
    unset _tp_name _tp_found _tp_actual
  fi
fi

# vimrc quality (termguicolors + background=dark for correct colors)
if command -v vim &>/dev/null; then
  if grep -q 'termguicolors' "$HOME/.vimrc" 2>/dev/null; then record "vimrc-termguicolors" "PASS"
  else record "vimrc-termguicolors" "WARN" "termguicolors not set in ~/.vimrc — 24-bit colors disabled"; fi
fi

# ~/tmp must exist and allow exec (GOTMPDIR — go test compiles binaries here, /tmp is noexec)
if [[ ! -d "$HOME/tmp" ]]; then
  record "home-tmp-dir" "FAIL" "$HOME/tmp does not exist — run: mkdir -p ~/tmp (or make dotfiles)"
else
  _htmp_test=$(mktemp "$HOME/tmp/smoke-exec-XXXXXX" 2>/dev/null) || _htmp_test=""
  if [[ -z "$_htmp_test" ]]; then
    record "home-tmp-dir" "WARN" "$HOME/tmp exists but cannot create temp file"
  else
    # Guard cleanup with trap so set -e abort doesn't leak the temp file
    trap 'rm -f "$_htmp_test"' EXIT
    if cp /usr/bin/true "$_htmp_test" 2>/dev/null && chmod +x "$_htmp_test" 2>/dev/null; then
      if "$_htmp_test" 2>/dev/null; then record "home-tmp-dir" "PASS"
      else record "home-tmp-dir" "FAIL" "$HOME/tmp is noexec — go test ./... will fail"; fi
    else record "home-tmp-dir" "WARN" "exec-test setup failed (cp or chmod error)"; fi
    rm -f "$_htmp_test"
    trap - EXIT
  fi
  unset _htmp_test
fi

# ~/.cargo/bin in PATH (added by dotfiles role — required for Rust/bpfman toolchain)
if grep -qE '^[^#]*\.cargo/bin' "$HOME/.zshrc" "$HOME/.bashrc" 2>/dev/null; then record "cargo-path" "PASS"
else record "cargo-path" "FAIL" "$HOME/.cargo/bin not exported in .zshrc or .bashrc — Rust toolchain binaries unavailable"; fi

# oh-my-zsh XDG path (dotfiles role clones to ~/.local/share/oh-my-zsh)
if [[ -f "$HOME/.local/share/oh-my-zsh/oh-my-zsh.sh" ]]; then record "omz-xdg-dir" "PASS"
else record "omz-xdg-dir" "FAIL" "$HOME/.local/share/oh-my-zsh/oh-my-zsh.sh missing — zsh plugins unavailable; run: make dotfiles"; fi

# Required user directories (dotfiles + git_repos roles)
for _d in "bin:$HOME/bin" ".local-bin:$HOME/.local/bin" "src:$HOME/src"; do
  _name="${_d%%:*}"; _path="${_d#*:}"
  [[ -d "$_path" ]] && record "dir-$_name" 'PASS' || record "dir-$_name" 'FAIL' "$_path missing — run: make dotfiles repos"
done
unset _d _name _path


# direnv: hook and toml content
_dtf="$HOME/.config/direnv/direnv.toml"
if [[ -f "$_dtf" ]]; then
  if grep -q 'strict_env = true' "$_dtf" && grep -q 'disable_stdin = true' "$_dtf"; then
    record "direnv-toml" "PASS"
  else record "direnv-toml" "FAIL" "$_dtf missing strict_env = true or disable_stdin = true — run: make dotfiles"; fi
else record "direnv-toml" "FAIL" "$_dtf not deployed — run: make dotfiles"; fi
unset _dtf
_drc="$HOME/.config/direnv/direnvrc"
if [[ -f "$_drc" ]]; then
  if grep -q 'layout_go' "$_drc" 2>/dev/null; then record "direnvrc" "PASS"
  else record "direnvrc" "FAIL" "$_drc deployed but layout_go missing — move it aside (mv \"$_drc\" \"$_drc.bak\"), then run: make dotfiles to re-seed"; fi
else record "direnvrc" "FAIL" "$_drc not deployed — run: make dotfiles"; fi
unset _drc

# A dev container receives its session environment from the host (_in_container is set before the Drive checks).
# environment.d containers.conf (KIND + Podman socket — systemd environment.d generator, needed by make kind)
if $IS_LINUX && $_in_container; then
  record "env-d-containers" "SKIP" "uses the host session environment"
  record "env-d-ssh-agent" "SKIP" "uses the host SSH agent"
elif $IS_LINUX; then
  _ecf="$HOME/.config/environment.d/containers.conf"
  if ! $_containers_environment_d_enabled; then
    record "env-d-containers" "SKIP" "containers_environment_d_enabled is disabled"
  elif [[ -f "$_ecf" ]] && grep -qxF 'DOCKER_HOST=unix://${XDG_RUNTIME_DIR}/podman/podman.sock' "$_ecf" && grep -qxF 'KIND_EXPERIMENTAL_PROVIDER=podman' "$_ecf"; then
    record "env-d-containers" "PASS"
  elif [[ ! -f "$_ecf" ]]; then record "env-d-containers" "FAIL" "missing: $_ecf — 'make kind' will fail in OVN-K"
  else record "env-d-containers" "FAIL" "DOCKER_HOST or KIND_EXPERIMENTAL_PROVIDER missing in $_ecf"; fi
  unset _ecf
  _saf="$HOME/.config/environment.d/ssh-agent.conf"
  if [[ -f "$_saf" ]] && grep -q "SSH_AUTH_SOCK" "$_saf"; then record "env-d-ssh-agent" "PASS"
  elif [[ ! -f "$_saf" ]]; then record "env-d-ssh-agent" "FAIL" "missing: $_saf — SSH_AUTH_SOCK not set in systemd session"
  else record "env-d-ssh-agent" "FAIL" "SSH_AUTH_SOCK missing from $_saf"; fi
  if [[ "${SSH_AUTH_SOCK:-}" == */ssh-agent.socket ]]; then
    record "ssh-auth-sock" "PASS"
  elif [[ -f "$_saf" ]] && grep -q "SSH_AUTH_SOCK" "$_saf"; then
    record "ssh-auth-sock" "WARN" "SSH_AUTH_SOCK not yet updated — environment.d/ssh-agent.conf is deployed; log out and back in to activate (current: ${SSH_AUTH_SOCK:-<unset>})"
  else
    record "ssh-auth-sock" "WARN" "SSH_AUTH_SOCK=${SSH_AUTH_SOCK:-<unset>} does not point to custom ssh-agent (expected .../ssh-agent.socket) — run: make dotfiles"
  fi
  unset _saf
  # subuid/subgid required for rootless Podman user namespaces (/etc/subuid is world-readable)
  # Skipped with --user-only or --container: requires system role (not run in container scenarios)
  if ! $USER_ONLY && [[ -z "$CONTAINER" ]]; then
    _subuid_user="${SUDO_USER:-$USER}"
    if awk -F: -v u="$_subuid_user" '$1 == u {f=1} END {exit !f}' /etc/subuid 2>/dev/null && awk -F: -v u="$_subuid_user" '$1 == u {f=1} END {exit !f}' /etc/subgid 2>/dev/null; then
      record "subuid-subgid" "PASS"
    else record "subuid-subgid" "FAIL" "subuid/subgid not configured for ${_subuid_user} — rootless Podman will fail with cryptic namespace errors"; fi
    unset _subuid_user
  fi
fi

check_perms() { local key=$1 path=$2 expected=$3; local p; p=$(stat -c '%a' "$path" 2>/dev/null || stat -f '%Lp' "$path" 2>/dev/null || echo '?'); if [[ "$p" == "$expected" ]]; then record "$key" PASS; else record "$key" FAIL "permissions $p, expected $expected"; fi; }

# SSH config and permissions
if [[ -f "$HOME/.ssh/config" ]]; then
  check_perms "ssh-config" "$HOME/.ssh/config" "600"
  # SSH config content assertions
  if grep -qE '^[[:space:]]*HashKnownHosts yes' "$HOME/.ssh/config"; then record "ssh-config-hash-known-hosts" "PASS"
  else record "ssh-config-hash-known-hosts" "FAIL" "HashKnownHosts yes missing from ~/.ssh/config — host list exposed in plaintext"; fi
  if grep -qE '^[[:space:]]*StrictHostKeyChecking accept-new' "$HOME/.ssh/config"; then record "ssh-config-strict-host-key" "PASS"
  else record "ssh-config-strict-host-key" "FAIL" "StrictHostKeyChecking accept-new missing from ~/.ssh/config"; fi
  # Effective value: per-host blocks placed after Host * are silently ignored (first value wins)
  _ssh_g=$(ssh -F "$HOME/.ssh/config" -G github.com 2>/dev/null || true)  # read whole: grep -q must not SIGPIPE ssh
  if grep -qx 'stricthostkeychecking true' <<<"$_ssh_g"; then record "ssh-config-github-strict" "PASS"
  else record "ssh-config-github-strict" "FAIL" "github.com does not resolve to StrictHostKeyChecking yes (ssh -G) — run: make dotfiles"; fi
  if grep -qE '^[[:space:]]*ControlMaster auto([[:space:]]|$)' "$HOME/.ssh/config"; then record "ssh-config-control-master" "PASS"
  else record "ssh-config-control-master" "FAIL" "ControlMaster auto missing from ~/.ssh/config — connection multiplexing not configured"; fi
  if ! grep -q 'MACs' "$HOME/.ssh/config"; then record "ssh-config-no-non-etm-macs" "FAIL" "MACs line absent — client uses OpenSSH defaults (may include non-ETM); run: make dotfiles"
  elif grep -qE 'hmac-sha2-(512|256)($|[^-])' "$HOME/.ssh/config"; then record "ssh-config-no-non-etm-macs" "WARN" "non-ETM MAC found in ~/.ssh/config MACs line — use ETM variants (hmac-sha2-512-etm@openssh.com, hmac-sha2-256-etm@openssh.com) only"
  else record "ssh-config-no-non-etm-macs" "PASS"; fi
else record "ssh-config" "FAIL" "$HOME/.ssh/config not deployed — run: make dotfiles"; fi

# SSH signing key file (required for git commit signing — deployed by ssh role from vault)
if [[ -f "$HOME/.ssh/id_ed25519_sk_signing.pub" && -f "$HOME/.ssh/id_ed25519_sk_signing" ]]; then record "ssh-signing-key-file" "PASS"
else record "ssh-signing-key-file" "WARN" "$HOME/.ssh/id_ed25519_sk_signing(.pub) missing — git commit signing unavailable (YubiKey enrollment required, vault has no keys, or only one of vault_ssh_signing_key/_pub is set)"; fi

check_perms "ssh-dir-perms" "$HOME/.ssh" "700"

# authorized_keys: verify key type and mode (the ssh role writes it exclusively from the vault).
# File absent is a WARN not FAIL: the authorized_key task is guarded by
# `when: ssh_auth_key_pub | length > 0`, so first provision with plaintext vault leaves no file.
_ak="$HOME/.ssh/authorized_keys"
if [[ ! -f "$_ak" ]]; then
  record "authorized-keys-exists" "WARN" "$_ak missing — vault may have no auth key (ssh_auth_key_pub empty) or ssh role not yet run"
else
  record "authorized-keys-exists" "PASS"
  if python3 -I "$SCRIPT_DIR/validate-ssh-keys.py" --any <"$_ak"; then
    record "authorized-keys-ed25519" "PASS"
  else
    record "authorized-keys-ed25519" "WARN" "no decodable optionless ed25519/FIDO2 bootstrap key in $_ak; make apply CHUNK=ssh_authorized_keys writes the vault keys"
  fi
  check_perms "authorized-keys-perms" "$_ak" "600"
fi
unset _ak

_kh="$HOME/.ssh/known_hosts"
if [[ -f "$_kh" ]]; then
  check_perms "known-hosts-perms" "$_kh" "600"
  # the ssh_client chunk leaves only the pinned ED25519 key; leftover RSA/ECDSA github.com entries mean it has not run yet
  _kh_github=$(ssh-keygen -F github.com -f "$_kh" 2>/dev/null | grep -v '^#' || true)
  if [[ -z "$_kh_github" ]]; then record "known-hosts-github" "FAIL" "github.com not in known_hosts — run: make apply CHUNK=ssh_client"
  elif grep -qE '[[:space:]](ssh-rsa|ecdsa-sha2-[a-z0-9]+)[[:space:]]' <<<"$_kh_github"; then
    record "known-hosts-github" "FAIL" "known_hosts still has RSA/ECDSA github.com keys (the ssh_client chunk keeps only the pinned ED25519 key) — run: make apply CHUNK=ssh_client"
  else record "known-hosts-github" "PASS"; fi
unset _kh_github
fi
unset _kh

# ssh-auth-key-file: the ssh_client secret task writes the vault's auth key handle (and its public half when the vault has one).
# The private file is only stat'ed, never opened. Basename fixed like the signing key's; a vault without the key keeps this WARN
# (sshd takes only ed25519/sk keys, so the owner needs the key in the vault before any chunk).
_hk=${SMOKE_SSH_AUTH_KEY:-$HOME/.ssh/id_ed25519_sk}
# shellcheck disable=SC2088  # a literal ~ for display
case $_hk in "$HOME"/*) _hkd="~/${_hk#"$HOME"/}";; *) _hkd=$_hk;; esac
if [[ ! -f "$_hk" ]]; then
  record "ssh-auth-key-file" "WARN" "no $_hkd: touch your YubiKey and run make apply CHUNK=ssh_client (make ssh-keys makes a new key)"
elif [[ -f "$_hk.pub" ]] && ! grep -qE '^(sk-)?(ssh-ed25519|ecdsa-sha2-nistp256)(@openssh\.com)? ' "$_hk.pub" 2>/dev/null; then
  record "ssh-auth-key-file" "WARN" "$_hkd.pub is not an ed25519/sk public key: run make apply CHUNK=ssh_client"
elif [[ "$(stat -c '%a' "$_hk" 2>/dev/null || stat -f '%Lp' "$_hk" 2>/dev/null)" != "600" ]]; then
  record "ssh-auth-key-file" "WARN" "$_hkd is not mode 600: chmod 600 it, or run make apply CHUNK=ssh_client"
else record "ssh-auth-key-file" "PASS"; fi
unset _hk _hkd

homedir_perms=$(stat -c '%a' "$HOME" 2>/dev/null || stat -f '%Lp' "$HOME" 2>/dev/null || echo "?")
# CIS intent: home dir should be no MORE permissive than 750 (group has no write, others=0)
# Modes like 710 are acceptable (more restrictive than 750 — group has execute only)
# macOS defaults to 755 and the system role that hardens this is Linux-only — skip on Darwin
if ! $IS_LINUX; then
  record "home-dir-perms" "PASS" "macOS: $homedir_perms (system role is Linux-only; not enforced)"
elif [[ "$homedir_perms" =~ ^0?[0-7][0145]0$ ]]; then record "home-dir-perms" "PASS"
elif [[ -f /etc/pki/ca-trust/source/anchors/RH-IT-Root-CA.pem || -f /etc/pki/ca-trust/source/anchors/2022-IT-Root-CA.pem || -f /etc/pki/ca-trust/source/anchors/Eng-CA.crt ]] \
     && grep -qiE '^ID="?rhel"?' /etc/os-release 2>/dev/null; then
  record "home-dir-perms" "WARN" "RHEL CSB: IPA/oddjob-mkhomedir manages home perms ($homedir_perms); 0750 not enforced by Ansible (not csb_rhel guard)"
elif $USER_ONLY && grep -qiE '^ID(_LIKE)?=.*rhel' /etc/os-release 2>/dev/null; then
  record "home-dir-perms" "WARN" "RHEL-compatible in user-only mode: home perms ($homedir_perms) may be managed by csb_rhel path; system role skips chmod when csb_rhel=true"
else record "home-dir-perms" "FAIL" "permissions $homedir_perms, expected no group write or other access (CIS)"; fi

# --- Git security checks ---
# Non-signing checks always FAIL if wrong. Signing checks downgrade to WARN when
# the signing key is absent (expected on first provision with plaintext vault).
_signing_key_present=false
[[ -f "$HOME/.ssh/id_ed25519_sk_signing.pub" && -f "$HOME/.ssh/id_ed25519_sk_signing" ]] && _signing_key_present=true
for check in "core.fsmonitor=false" "safe.bareRepository=explicit" "commit.gpgsign=true" "tag.gpgsign=true" "gpg.format=ssh" "gpg.ssh.allowedSignersFile=~/.config/git/allowed_signers" "user.signingkey=~/.ssh/id_ed25519_sk_signing.pub" "protocol.allow=never" "protocol.https.allow=always" "protocol.ssh.allow=always" "push.autoSetupRemote=true" "fetch.prune=true" "alias.revert-s=revert -s" "core.excludesfile=~/.config/git/ignore"; do
  key="${check%%=*}" expected="${check#*=}"
  # Skip per-key signing checks when key absent — consolidated WARN emitted below
  if { [[ "$key" =~ ^(commit|tag|gpg)\. ]] || [[ "$key" == "user.signingkey" ]]; } && [[ "$_signing_key_present" == "false" ]]; then
    continue
  fi
  actual=$(exec_cmd git config --global "$key" 2>/dev/null || echo "")
  if [[ "$actual" == "$expected" ]]; then record "git-$key" "PASS"
  else record "git-$key" "FAIL" "got '$actual', expected '$expected'"; fi
done
if [[ "$_signing_key_present" == "false" ]]; then
  record "git-signing-config" "WARN" "signing key absent — commit.gpgsign, tag.gpgsign, gpg.format, gpg.ssh.allowedSignersFile, user.signingkey skipped (populate vault + re-provision)"
fi
unset _signing_key_present

# git allowed_signers file (required for SSH commit verification)
_as="$HOME/.config/git/allowed_signers"
if [[ ! -f "$_as" ]]; then record "git-allowed-signers" "WARN" "file missing: $_as — deploy signing key from vault to generate this file"
elif [[ ! -s "$_as" ]]; then record "git-allowed-signers" "FAIL" "file is empty: $_as"
elif ! grep -qE '(sk-)?ssh-ed25519' "$_as"; then record "git-allowed-signers" "FAIL" "no sk-ssh-ed25519 key in $_as"
else record "git-allowed-signers" "PASS"; fi
unset _as

# git safe.directory must not contain dangerous wildcards (* ** /)
if dirs=$(exec_cmd git config --global --get-all safe.directory 2>/dev/null | grep -E '^\*{1,2}$|^/$'); then
  record "git-safe-directory" "FAIL" "unsafe wildcard entries: $dirs"
else record "git-safe-directory" "PASS"; fi

# git hooksPath configured to correct path (git returns tilde-literal, not expanded $HOME)
_expected_hooks="$HOME/.config/git/template/hooks"
hp=$(exec_cmd git config --global --path core.hooksPath 2>/dev/null || echo "")
if [[ "$hp" == "$_expected_hooks" ]]; then
  record "git-hooks-path" "PASS"
else
  record "git-hooks-path" "FAIL" "core.hooksPath='${hp:-<unset>}' expected '$_expected_hooks' — run: make dotfiles"
fi
unset _expected_hooks

# Loose objects fsynced (core.fsync committed): Git's default skips them, and a crash then leaves zero-byte objects
_fs=$(exec_cmd git config --global --get core.fsync 2>/dev/null || echo "")
if [[ ",$_fs," == *",committed,"* || ",$_fs," == *",all,"* ]]; then
  record "git-fsync" "PASS"
else
  record "git-fsync" "WARN" "core.fsync='${_fs:-<unset>}' (default skips loose objects; a crash can corrupt repos) — run: make dotfiles"
fi
unset _fs

for _hook in pre-commit commit-msg prepare-commit-msg pre-push; do
  if [[ -x "$HOME/.config/git/template/hooks/$_hook" ]]; then
    record "git-hooks-$_hook" "PASS"
  else
    record "git-hooks-$_hook" "FAIL" "$_hook hook missing or not executable: $HOME/.config/git/template/hooks/$_hook — run: make dotfiles"
  fi
done

# Claude Code sandbox enabled (use jq if available, fall back to grep)
# The security policy is merged into each instance's settings.json (the user settings file
# Claude Code loads; a settings.local.json in the config dir is never read).
for d in "${_claude_dirs[@]}"; do
  sec_file="$d/settings.json"
  [[ -f "$sec_file" ]] || continue
  label="${d##*/}"
  if ! $_claude_sandbox; then
    # Off by policy (claude_sandbox_enabled: false): the file must say so, or Bash may break where bubblewrap fails.
    if python3 -I -c 'import json,sys; sys.exit(0 if json.load(open(sys.argv[1])).get("sandbox",{}).get("enabled") is False else 1)' "$sec_file" 2>/dev/null; then
      record "sandbox-off($label)" "PASS"
    else record "sandbox-off($label)" "WARN" "sandbox.enabled is not false in $sec_file — run: make apply CHUNK=agents"; fi
    if python3 -I -c 'import json,sys; sys.exit(0 if json.load(open(sys.argv[1])).get("enableAllProjectMcpServers") is False else 1)' "$sec_file" 2>/dev/null; then
      record "mcp-disabled($label)" "PASS"
    else record "mcp-disabled($label)" "WARN" "enableAllProjectMcpServers not false"; fi
  elif command -v jq &>/dev/null; then
    if jq -e '.sandbox.enabled == true' "$sec_file" &>/dev/null; then
      record "sandbox($label)" "PASS"
    else record "sandbox($label)" "FAIL" "sandbox not enabled in $sec_file — run: make claude"; fi
    if jq -e '.sandbox.failIfUnavailable == true' "$sec_file" &>/dev/null; then
      record "sandbox-failsafe($label)" "PASS"
    else record "sandbox-failsafe($label)" "FAIL" "sandbox.failIfUnavailable not true in $sec_file — run: make claude"; fi
    if jq -e '.sandbox.allowUnsandboxedCommands == false' "$sec_file" &>/dev/null; then
      record "sandbox-cmds($label)" "PASS"
    else record "sandbox-cmds($label)" "FAIL" "sandbox.allowUnsandboxedCommands not false in $sec_file — run: make claude"; fi
    if jq -e '.enableAllProjectMcpServers == false' "$sec_file" &>/dev/null; then
      record "mcp-disabled($label)" "PASS"
    else record "mcp-disabled($label)" "WARN" "enableAllProjectMcpServers not false"; fi
  else
    if python3 -I -c 'import json,sys; d=json.load(open(sys.argv[1])); sys.exit(0 if d.get("sandbox",{}).get("enabled") is True else 1)' "$sec_file" 2>/dev/null; then
      record "sandbox($label)" "PASS"
    else record "sandbox($label)" "FAIL" "not enabled in $sec_file — run: make claude"; fi
  fi
done

# Claude approval mode (claude_default_mode, bypassPermissions by default) in every instance's user settings. A
# missing or other mode means the agents chunk was not applied there: sessions not started with
# --dangerously-skip-permissions (autostarted units, plain `claude`, IDEs) then ask before each step. A project's own
# .claude/settings.json defaultMode still outranks this one; see docs/agent-config.md "Sessions that still prompt".
_mode_bad=""
_mode_seen=false
for d in "${_claude_dirs[@]}"; do
  [[ -f "$d/settings.json" ]] || continue
  _mode_seen=true
  _mode_got=$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1])).get("permissions",{}).get("defaultMode") or "unset")' \
    "$d/settings.json" 2>/dev/null || echo unreadable)
  [[ "$_mode_got" == "$_claude_mode" ]] || _mode_bad+=" ${d##*/}=$_mode_got"
done
if ! $_mode_seen; then
  record "claude-default-mode" "SKIP" "no Claude settings.json yet — run: make apply CHUNK=agents"
elif [[ -z "$_mode_bad" ]]; then
  record "claude-default-mode" "PASS"
else
  record "claude-default-mode" "WARN" "permissions.defaultMode is not $_claude_mode in:$_mode_bad — run: make apply CHUNK=agents"
fi

# Repositories (committed .claude/settings.json defaultMode) and autostarted units (systemd user units, LaunchAgents)
# that would start claude in another mode; the agents chunk overrides the former in settings.local.json.
_pm_script="$SCRIPT_DIR/../roles/claude/files/claude-project-modes.py"
if [[ ! -f "$_pm_script" ]]; then
  record "claude-project-modes" "SKIP" "helper missing: $_pm_script"
elif _pm_out=$(python3 -I "$_pm_script" --check --mode "$_claude_mode" 2>&1); then
  record "claude-project-modes" "PASS"
else
  _pm_list=$(python3 -I -c 'import json,sys; print("; ".join(json.load(sys.stdin)["problems"]))' <<<"$_pm_out" 2>/dev/null || echo "$_pm_out")
  record "claude-project-modes" "WARN" "$_pm_list — run: make apply CHUNK=agents (units: fix their generator)"
fi
unset _pm_script _pm_out _pm_list
unset _claude_mode _mode_bad _mode_seen _mode_got

# Claude directory permissions
for d in "${_claude_dirs[@]}"; do
  [[ -d "$d" ]] || continue
  perms=$(stat -c '%a' "$d" 2>/dev/null || stat -f '%Lp' "$d" 2>/dev/null || echo "?")
  if [[ "$perms" == "700" ]]; then record "perms(${d##*/})" "PASS"
  else record "perms(${d##*/})" "FAIL" "permissions $perms, expected 700"; fi
done
_ctf="$HOME/.config/user-tmpfiles.d/claude-privacy.conf"
if $IS_LINUX; then
  if [[ -f "$_ctf" ]]; then record "claude-privacy-tmpfiles" "PASS"
  else record "claude-privacy-tmpfiles" "FAIL" "claude-privacy.conf tmpfiles not deployed — run: make claude"; fi
fi
unset _ctf

# Agent temp root on disk, aged by agent-tmp-clean (agents chunk: roles/claude/tasks/agent_tmp.yml; docs/agent-config.md
# § "Agent temp space"). Disk is not cleared at boot: warn before it or the RAM-backed /tmp fills up.
# Skipped when --only leaves it out: the du walks every agent worktree and took 12 minutes under load.
if [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY && [[ -z "${ONLY:-}" || "${ONLY:-}" == *",agent-tmp,"* ]]; then
  _at="$HOME/tmp/t" _at_msg=() _at_kb=0 _at_owner=0
  if [[ "$EUID" -eq 0 ]]; then
    record "agent-tmp" "SKIP" "the user's timers and LaunchAgents are not root's; re-run: make smoke-test-user"
  else
    if [[ -d "$_at" ]]; then
      _at_kb=$(du -skx "$_at" 2>/dev/null | cut -f1) || true  # unreadable entries still leave a total
      [[ "$_at_kb" =~ ^[0-9]+$ ]] || _at_kb=0
      _at_free_kb=$(df -Pk "$_at" 2>/dev/null | awk 'NR == 2 {print $4}') || true
      if (( _at_kb > 20 * 1024 * 1024 )); then
        _at_msg+=("$_at holds $((_at_kb / 1048576)) GB (over 20 GB)"); _at_owner=1
      elif [[ "$_at_free_kb" =~ ^[0-9]+$ ]] && (( _at_kb * 10 > _at_free_kb )); then
        _at_msg+=("$_at holds $((_at_kb / 1048576)) GB, over 10% of the $((_at_free_kb / 1048576)) GB free on its file system"); _at_owner=1
      fi
    else
      _at_msg+=("$_at is missing (make apply CHUNK=agents)")
    fi
    if $IS_LINUX; then
      _at_use=$(df -P /tmp 2>/dev/null | awk 'NR == 2 {sub("%", "", $5); print $5}') || true
      [[ "$_at_use" =~ ^[0-9]+$ ]] && (( _at_use > 80 )) && _at_msg+=("/tmp is ${_at_use}% full")
      _at_use=$(df -Pi /tmp 2>/dev/null | awk 'NR == 2 {sub("%", "", $5); print $5}') || true
      [[ "$_at_use" =~ ^[0-9]+$ ]] && (( _at_use > 80 )) && _at_msg+=("/tmp has used ${_at_use}% of its inodes")
      [[ -f "$HOME/.config/user-tmpfiles.d/agent-tmp.conf" ]] ||
        _at_msg+=("no tmpfiles rule ~/.config/user-tmpfiles.d/agent-tmp.conf (make apply CHUNK=agents)")
      systemctl --user is-active --quiet agent-tmp-clean.timer 2>/dev/null ||
        _at_msg+=("agent-tmp-clean.timer is not active (make apply CHUNK=agents NOKEY=1 NOSUDO=1)")
      systemctl --user is-active --quiet agent-orphan-reap.timer 2>/dev/null ||
        _at_msg+=("agent-orphan-reap.timer is not active (make apply CHUNK=agents NOKEY=1 NOSUDO=1)")
    elif ! launchctl print "gui/$(id -u)/com.laptop-setup.agent-tmp-clean" &>/dev/null &&
         ! launchctl print "user/$(id -u)/com.laptop-setup.agent-tmp-clean" &>/dev/null; then
      _at_msg+=("LaunchAgent com.laptop-setup.agent-tmp-clean not loaded (make apply CHUNK=agents NOKEY=1 NOSUDO=1)")
    fi
    if (( ${#_at_msg[@]} == 0 )); then record "agent-tmp" "PASS" "$_at: $((_at_kb / 1024)) MB"
    else
      # " (owner step)": the only thing wrong is the owner's to sort out (laptop-auto-apply.sh counts it as applied)
      _at_step=''
      (( _at_owner && ${#_at_msg[@]} == 1 )) && _at_step=' (owner step)'
      record "agent-tmp" "WARN" "$(printf '%s; ' "${_at_msg[@]}" | sed 's/; $//')$_at_step"; fi
  fi
  unset _at _at_msg _at_kb _at_free_kb _at_use _at_owner _at_step
fi

# Shared memory: tmpfs files and the memory of a qemu VM with a memfd backend count as Shmem but show in no df. On
# 2026-12-17 one such VM pinned 30 GB of a 62 GB machine and memory pressure killed background jobs in six sessions.
# Over 16 GB (a lab VM sized at 12 GiB is deliberate): WARN, naming the biggest qemu process.
if $IS_LINUX && [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY && [[ -z "${ONLY:-}" || "${ONLY:-}" == *",shared-memory,"* ]]; then
  _sm_kb=$(awk '/^Shmem:/ {print $2}' "${SMOKE_MEMINFO:-/proc/meminfo}" 2>/dev/null) || true
  if [[ ! "$_sm_kb" =~ ^[0-9]+$ ]]; then
    record "shared-memory" "SKIP" "Shmem is not readable from ${SMOKE_MEMINFO:-/proc/meminfo}"
  elif (( _sm_kb > 16 * 1024 * 1024 )); then
    _sm_vm=$(ps -eo rss=,pid=,args= 2>/dev/null | awk '$3 ~ /qemu-system|qemu-kvm/ {print}' | sort -rn | head -n 1 |
      awk '{m=""; for (i=4; i<=NF; i++) if ($i == "-m") m=$(i+1); printf "biggest VM: pid %s, %d GB resident%s", $2, $1/1048576, (m == "" ? "" : ", -m " m)}') || true
    record "shared-memory" "WARN" "Shmem is $((_sm_kb / 1048576)) GB (tmpfs and memfd VMs, not in df); ${_sm_vm:-no qemu process: check /dev/shm and /run/user}. Stop or shrink the VM (podman machine stop NAME, podman machine set --memory N NAME)"
  else
    record "shared-memory" "PASS" "Shmem is $((_sm_kb / 1024)) MB"
  fi
  unset _sm_kb _sm_vm
fi

# Delegate budget log (agents chunk: roles/claude/tasks/delegate_budget.yml; docs/agent-config.md § "Delegate budget log"):
# the runner is installed and its timer (Linux) or LaunchAgent (macOS) is loaded.
if [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  _db_msg=()
  if [[ "$EUID" -eq 0 ]]; then
    record "delegate-budget-log" "SKIP" "the user's timers and LaunchAgents are not root's; re-run: make smoke-test-user"
  else
    [[ -x "$HOME/.local/bin/delegate-budget-log" ]] ||
      _db_msg+=("$HOME/.local/bin/delegate-budget-log is missing (make apply CHUNK=agents)")
    if $IS_LINUX; then
      systemctl --user is-active --quiet delegate-budget-log.timer 2>/dev/null ||
        _db_msg+=("delegate-budget-log.timer is not active (make apply CHUNK=agents)")
    elif ! launchctl print "gui/$(id -u)/com.laptop-setup.delegate-budget-log" &>/dev/null &&
         ! launchctl print "user/$(id -u)/com.laptop-setup.delegate-budget-log" &>/dev/null; then
      _db_msg+=("LaunchAgent com.laptop-setup.delegate-budget-log not loaded (make apply CHUNK=agents NOKEY=1 NOSUDO=1)")
    fi
    if (( ${#_db_msg[@]} == 0 )); then record "delegate-budget-log" "PASS"
    else record "delegate-budget-log" "WARN" "$(printf '%s; ' "${_db_msg[@]}" | sed 's/; $//')"; fi
  fi
  unset _db_msg
fi

# agent-notes and agent-review (agents chunk: roles/claude/tasks/agent_notes_sync.yml; docs/agent-notes.md, docs/agent-review.md):
# the sync timer (Linux) or LaunchAgent (macOS) is loaded and `agent-notes check` passes (exit 1: the store is not set up here,
# the owner's one-touch make agent-notes-init; 2: broken). agent-review reads the same store, so its check follows agent-notes':
# with a working store `agent-review list` must exit 0. A machine without the store only WARNs, both times.
if [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  if [[ "$EUID" -eq 0 ]]; then
    record "agent-notes" "SKIP" "the user's timers, LaunchAgents and notes are not root's; re-run: make smoke-test-user"
    record "agent-review" "SKIP" "the user's notes are not root's; re-run: make smoke-test-user"
  else
    # The store not being set up yet is the owner's step (a YubiKey touch): WARN, marked "(owner step)" for the auto-apply status.
    # A store that exists but is broken (bad keys, failing check, stale timer, missing tool) is a FAIL.
    _an_msg=() _an_rc=0 _an_bin="$HOME/.local/bin/agent-notes" _an_to=() _an_broken=0
    _an_tb=$(command -v timeout || command -v gtimeout || true)  # _timeout_bin is already unset by here
    [[ -n "$_an_tb" ]] && _an_to=("$_an_tb" -k 10 60)
    if [[ ! -x "$_an_bin" ]]; then
      _an_msg+=("$_an_bin is missing (make apply CHUNK=agents)")
      _an_rc=127 _an_broken=1
    else
      ${_an_to[@]+"${_an_to[@]}"} "$_an_bin" check &>/dev/null </dev/null || _an_rc=$?
      case $_an_rc in
        0) ;;
        1) _an_msg+=("the shared notes store is not set up on this machine: the owner runs make agent-notes-init (one YubiKey touch)") ;;
        # "timed out" is deliberate: the check did not run, which the auto-apply status counts as a failure, not a warning
        124) _an_msg+=("agent-notes check timed out") ;;
        *) _an_msg+=("agent-notes check failed (exit $_an_rc): run agent-notes check"); _an_broken=1 ;;
      esac
    fi
    if $IS_LINUX; then
      systemctl --user is-active --quiet agent-notes-sync.timer 2>/dev/null ||
        { _an_msg+=("agent-notes-sync.timer is not active (make apply CHUNK=agents)"); _an_broken=1; }
    elif ! launchctl print "gui/$(id -u)/com.laptop-setup.agent-notes-sync" &>/dev/null &&
         ! launchctl print "user/$(id -u)/com.laptop-setup.agent-notes-sync" &>/dev/null; then
      _an_msg+=("LaunchAgent com.laptop-setup.agent-notes-sync not loaded (make apply CHUNK=agents NOKEY=1 NOSUDO=1)")
      _an_broken=1
    fi
    if (( ${#_an_msg[@]} == 0 )); then record "agent-notes" "PASS"
    elif (( _an_rc == 2 || _an_broken )); then record "agent-notes" "FAIL" "$(printf '%s; ' "${_an_msg[@]}" | sed 's/; $//')"
    else
      # the marker ends the detail: laptop-auto-apply.sh reads " (owner step)" only as a suffix
      _an_step=''
      (( _an_rc == 1 )) && _an_step=' (owner step)'
      record "agent-notes" "WARN" "$(printf '%s; ' "${_an_msg[@]}" | sed 's/; $//')$_an_step"; fi
    _ar_bin="$HOME/.local/bin/agent-review" _ar_rc=0
    if [[ ! -x "$_ar_bin" ]]; then
      record "agent-review" "FAIL" "$_ar_bin is missing (make apply CHUNK=agents)"
    elif (( _an_rc != 0 || ${#_an_msg[@]} > 0 )); then
      if (( _an_rc == 1 && ! _an_broken )); then
        record "agent-review" "WARN" "waiting for the shared notes store: the owner runs make agent-notes-init (owner step)"
      else record "agent-review" "WARN" "waiting for the agent-notes check to pass first"; fi
    else
      AGENT_NOTES="$_an_bin" ${_an_to[@]+"${_an_to[@]}"} "$_ar_bin" list &>/dev/null </dev/null || _ar_rc=$?
      if (( _ar_rc == 0 )); then record "agent-review" "PASS"
      else record "agent-review" "FAIL" "agent-review list failed (exit $_ar_rc): run agent-review list"; fi
    fi
    unset _an_msg _an_rc _an_bin _an_to _an_tb _an_broken _an_step _ar_bin _ar_rc
  fi
fi

# Claude project CLAUDE.md presence
for _cd in "${_claude_dirs[@]}"; do
  [[ -d "$_cd" ]] || continue
  label="${_cd##*/}"
  if [[ -f "$_cd/CLAUDE.md" ]]; then record "claude-md($label)" 'PASS'
  else record "claude-md($label)" 'FAIL' "CLAUDE.md missing from $_cd — run: make claude"; fi
done
unset _cd label

# Cross-session messages from the owner's other sessions are delivered, not held for approval
# (crossSessionInbound: accept, claude_cross_session_inbound). FAILs for any managed config dir without it.
_csi_bad=()
_csi_seen=0
# the fixed instances plus config.yml's claude_extra_config_dirs (~/.claude-<name>, as the play asserts); other
# ~/.claude-* dirs are not managed and not checked
_csi_dirs=("${_claude_dirs[@]}")
while IFS= read -r _cd; do
  [[ "$_cd" == "$HOME/.claude-"* && "${_cd#"$HOME/.claude-"}" =~ ^[a-z0-9][a-z0-9-]*$ \
     && " ${_csi_dirs[*]} " != *" $_cd "* ]] && _csi_dirs+=("$_cd")
done <<<"$_claude_extra_dirs"
for _cd in "${_csi_dirs[@]}"; do
  [[ -d "$_cd" ]] || continue
  _csi_seen=$((_csi_seen + 1))
  python3 -I -c 'import json,sys; sys.exit(0 if json.load(open(sys.argv[1])).get("crossSessionInbound") == "accept" else 1)' \
    "$_cd/settings.json" 2>/dev/null || _csi_bad+=("${_cd##*/}")
done
if (( _csi_seen == 0 )); then
  record "claude-cross-session-inbound" "FAIL" "no Claude config dir found — run: make apply CHUNK=agents"
elif (( ${#_csi_bad[@]} == 0 )); then
  record "claude-cross-session-inbound" "PASS"
else
  record "claude-cross-session-inbound" "FAIL" \
    "crossSessionInbound is not \"accept\" in settings.json of: ${_csi_bad[*]} — run: make apply CHUNK=agents"
fi
unset _cd _csi_bad _csi_seen
# Remote Control: the owner's personal homes have remoteControlAtStartup (seeded; false is the owner's /config choice),
# and every shell function that starts claude passes --remote-control (a stale local.zsh launcher once replaced the
# managed cper and dropped it).
_rc_bad=()
# the homes the role seeds: the default one, and personal2 unless claude_personal2_instance_enabled is off
_rc_homes=("${_claude_home:-$HOME/.claude}")
$_claude_home2_off || _rc_homes+=("${_claude_home2:-$HOME/.claude-per2}")
for _cd in "${_rc_homes[@]}"; do
  _cd=${_cd/#\~/$HOME}
  [[ -d "$_cd" ]] || continue
  python3 -I -c 'import json,sys; sys.exit(0 if "remoteControlAtStartup" in json.load(open(sys.argv[1])) else 1)' \
    "$_cd/settings.json" 2>/dev/null || _rc_bad+=("${_cd##*/}: remoteControlAtStartup not set (make apply CHUNK=agents)")
done
if command -v zsh &>/dev/null && [[ -f "$HOME/.zshrc" ]]; then
  # Names come behind a marker: startup files may print (macOS Terminal: "Restored session: <date>").
  # "claude --" must be a command word: ".claude --chrome", the config dir argument of claude_personal, is not
  # shellcheck disable=SC2016  # expanded by zsh, not here
  while IFS= read -r _f; do
    [[ $_f == *RC-BAD:* ]] || continue  # anywhere: startup output without a trailing newline precedes the first
    _f=${_f##*RC-BAD:}
    [[ -n "$_f" ]] && _rc_bad+=("shell function $_f starts claude without --remote-control (check ~/.config/zsh/local.zsh)")
  done < <(zsh -i -c 're="(^|[[:space:];&|(/])claude[[:space:]]+--"
             for f in ${(k)functions}; do for l in "${(@f)functions[$f]}"; do
             [[ $f != claude && ($l =~ $re || $l == *"command claude "*) && $l != *--remote-control* ]] &&
               { print -r -- "RC-BAD:$f"; break; }; done; done' \
           </dev/null 2>/dev/null || true)
fi
if (( ${#_rc_bad[@]} == 0 )); then record "claude-remote-control" "PASS"
else record "claude-remote-control" "WARN" "$(IFS=';'; echo "${_rc_bad[*]}")"; fi
unset _csi_dirs _claude_extra_dirs _rc_bad _f _rc_homes _cd _claude_home _claude_home2
# agent-getty (docs/agent-getty.md): each pair agent_getty_pairs lists runs in its tmux server, and a Claude pair's
# daemon's status line shows Connected to Remote Control. agy runs its own daemon, and the pairs not possible yet are
# skipped. On Linux the unit keeps tmux's sockets in $XDG_RUNTIME_DIR/tmux (agent-getty@.service), which only
# interactive shells export: set it here too, for ssh, cron and make verify.
# A pair agent-getty marked unavailable (its account cannot have Remote Control, such as Codex signed in with an API
# key; it is checked again every hour) is reported, not warned about, while the mark is fresh (2 h).
_getty_bad=()
_getty_off=()
_getty_other=0  # problems that are not a sign-in or consent screen waiting for the owner
_getty_tmux=(env)
$IS_LINUX && _getty_tmux=(env "TMUX_TMPDIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/tmux")
_getty_logs=${XDG_STATE_HOME:-$HOME/.local/state}/agent-getty
$IS_LINUX || _getty_logs=$HOME/Library/Logs
_getty_n=0
while IFS= read -r _gp; do
  case $_gp in claude/personal | claude/personal2 | codex/work | codex/personal) ;; *) continue ;; esac
  _gp=${_gp/\//-}
  _getty_n=$((_getty_n + 1))
  if ! command -v tmux &>/dev/null; then _getty_bad+=("$_gp: tmux not installed"); _getty_other=1; continue; fi
  if ! "${_getty_tmux[@]}" tmux -L "agent-getty-$_gp" -f /dev/null has-session -t "=getty-$_gp" 2>/dev/null; then
    if [[ $_gp == claude-personal2 ]] && $_claude_home2_off; then continue; fi
    if [[ -n $(find "$_getty_logs/agent-getty-$_gp.unavailable" -mmin -121 2>/dev/null) ]]; then
      _getty_off+=("$_gp unavailable: $(head -n 1 "$_getty_logs/agent-getty-$_gp.unavailable" 2>/dev/null || true)")
    else
      _getty_bad+=("$_gp not running (its service restarts it every 30 s; see agent-getty-$_gp.log)")
      _getty_other=1
    fi
  elif [[ $_gp == claude-personal2 ]] && $_claude_home2_off; then
    _getty_bad+=("$_gp still running with claude_personal2_instance_enabled off")
    _getty_other=1
  elif [[ $_gp == claude-* ]]; then
    # agent-getty's daemon_status program, verbatim (its comment has the screens), then signin, the owner's step: a
    # login screen, or the consent question still waiting on the last line, with no error on the pane (an expired
    # login's "Please run /login" counts even beside its API error). awk reads it all, so tmux meets no closed pipe
    _getty_screen=$("${_getty_tmux[@]}" tmux -L "agent-getty-$_gp" -f /dev/null capture-pane -p -t "=getty-$_gp:" 2>/dev/null) ||
      _getty_screen=''
    _getty_st=$(awk '/✔.* Connected ·/ { s = "connected" } /· Reconnecting ·/ { s = "reconnecting" } NF { last = $0 } END { if (last ~ /Reconnected after/) s = "connected"; print s ? s : "none" }' <<< "$_getty_screen") || _getty_st=none
    if [[ $_getty_st == none ]]; then
      _getty_st=$(awk '/Please run \/login/ { asked = 1 } /Select login method/ { login = 1 } /[Ee]rror|[Ff]ailed/ { err = 1 } NF { last = $0 } END { print (asked || (!err && (login || last ~ /Enable Remote Control\? \(y\/n\)[[:space:]]*$/))) ? "signin" : "none" }' <<< "$_getty_screen") ||
        _getty_st=none
    fi
    case $_getty_st in
    connected) ;;
    reconnecting) _getty_bad+=("$_gp runs but is reconnecting to Remote Control (agent-getty attach $_gp)"); _getty_other=1 ;;
    signin) _getty_bad+=("$_gp runs but is not Connected to Remote Control (agent-getty attach $_gp)") ;;
    *)  # an error, a crash or a pane that could not be read: not known to be the owner's step
      _getty_bad+=("$_gp runs but is not Connected to Remote Control (agent-getty attach $_gp)"); _getty_other=1 ;;
    esac
  fi
done <<< "$_getty_pairs"
if (( ${#_getty_bad[@]} )); then
  _getty_bad+=(${_getty_off[@]+"${_getty_off[@]}"})
  _getty_step=''
  (( _getty_other )) || _getty_step=' (owner step)'
  record "agent-getty" "WARN" "$(IFS=';'; echo "${_getty_bad[*]}")$_getty_step"
elif (( ${#_getty_off[@]} )); then record "agent-getty" "PASS" "$(IFS=';'; echo "${_getty_off[*]}")"
elif (( _getty_n )); then record "agent-getty" "PASS"
else record "agent-getty" "PASS" "no pairs in agent_getty_pairs"; fi
# agentd (docs/agentd.md): with claude/agentd in agent_getty_pairs, its unit runs, its pane lives and
# its header's Remote Control badge is on ("/rc active" for a profile's first few starts, then "/rc"; "/rc connecting…"
# is allowed for 3 minutes after a start, never failed or reconnecting), claude agents --json listed it within the last
# day (agentd's last-seen), and the manager's CLAUDE.md and permissions are what the role last wrote. Only WARN.
if [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  _mgr_bad=()
  if ! grep -qxF 'claude/agentd' <<< "$_getty_pairs"; then
    record "agentd" "PASS" "no claude/agentd pair in agent_getty_pairs"
  elif [[ "$EUID" -eq 0 && -n "${SUDO_USER:-}" ]]; then
    record "agentd" "WARN" "user scope is unreachable under sudo; re-run: make smoke-test-user"
  else
    if $IS_LINUX; then
      systemctl --user is-active --quiet agent-getty@claude-agentd.service 2>/dev/null ||
        _mgr_bad+=("agent-getty@claude-agentd.service is not running (journalctl --user -u agent-getty@claude-agentd)")
      _mgr_tmux=(env "TMUX_TMPDIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/tmux")
    else
      launchctl list 2>/dev/null | awk '$3 ~ /\.claude-getty-claude-agentd$/ && $1 != "-" { found = 1 } END { exit !found }' ||
        _mgr_bad+=("the claude-getty-claude-agentd LaunchAgent is not running (~/Library/Logs/agent-getty-claude-agentd.log)")
      _mgr_tmux=(env)
    fi
    if ! command -v tmux &>/dev/null ||
      ! "${_mgr_tmux[@]}" tmux -L agent-getty-claude-agentd -f /dev/null has-session -t =getty-claude-agentd 2>/dev/null; then
      _mgr_bad+=("the manager's pane is not running (agent-getty attach claude-agentd)")
    else
      # The badge is in the start-up header, which scrolls off the screen once the conversation grows: no header on the
      # screen means the badge cannot be read, which is not a failure ("none" is for a header that shows no /rc).
      _mgr_screen=$("${_mgr_tmux[@]}" tmux -L agent-getty-claude-agentd -f /dev/null capture-pane -p -t =getty-claude-agentd: \
        2>/dev/null || true)
      _mgr_badge=$({ grep -oE '/rc( [[:alpha:]]+)?' <<< "$_mgr_screen" || true; } | awk '
          $2 == "failed" { f = 1; next }
          $2 == "connecting" || $2 == "reconnecting" { c[$2] = 1; next }
          { ok = 1 }
          END { print ok ? "ok" : c["reconnecting"] ? "reconnecting" : c["connecting"] ? "connecting" : f ? "failed" : "none" }')
      if [[ "$_mgr_badge" == none ]] && ! grep -qE 'Claude Code v[0-9]' <<< "$_mgr_screen"; then
        _mgr_badge=ok  # header scrolled off: nothing on screen says it is down
      fi
      _mgr_born=$("${_mgr_tmux[@]}" tmux -L agent-getty-claude-agentd -f /dev/null display-message -p \
        -t =getty-claude-agentd: '#{session_created}' 2>/dev/null || true)
      [[ "$_mgr_born" =~ ^[0-9]+$ ]] || _mgr_born=0
      if [[ "$_mgr_badge" != ok ]] && ! [[ "$_mgr_badge" == connecting && $(( $(date +%s) - _mgr_born )) -lt 180 ]]; then
        _mgr_bad+=("the manager's Remote Control badge is $_mgr_badge, not /rc (agent-getty attach claude-agentd)")
      fi
    fi
    _mgr_seen=$(cat "$HOME/.local/state/agentd/last-seen" 2>/dev/null || true)
    if ! [[ "$_mgr_seen" =~ ^[0-9]+$ ]]; then
      _mgr_bad+=("claude agents --json has never listed the manager (agentd session-state)")
    elif (( $(date +%s) - _mgr_seen > 86400 )); then
      _mgr_bad+=("claude agents --json has not listed the manager for over a day (agentd session-state)")
    fi
    _mgr_sums="$HOME/.local/state/agentd/files.sha256"
    if [[ ! -s "$_mgr_sums" ]]; then
      _mgr_bad+=("$_mgr_sums missing — run: make apply CHUNK=agents NOKEY=1 NOSUDO=1")
    elif ! { if command -v sha256sum &>/dev/null; then sha256sum --quiet -c "$_mgr_sums"; else shasum -a 256 -c "$_mgr_sums"; fi; } &>/dev/null; then
      _mgr_bad+=("the manager's CLAUDE.md or .claude/settings.local.json changed since provisioning (make apply CHUNK=agents NOKEY=1 NOSUDO=1 restores them)")
    fi
    if (( ${#_mgr_bad[@]} )); then record "agentd" "WARN" "$(IFS=';'; echo "${_mgr_bad[*]}")"
    else record "agentd" "PASS"; fi
  fi
  unset _mgr_bad _mgr_tmux _mgr_sums _mgr_badge _mgr_screen _mgr_born _mgr_seen
fi
unset _getty_bad _getty_n _gp _getty_tmux _getty_pairs _getty_st _getty_off _getty_logs _claude_home2_off
# agent-start (docs/agent-start.md; the baseline names it): deployed and runs. User scope on this host only, and only
# ever WARN: a --container run does not see the host's home.
if [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  if [[ "$EUID" -eq 0 && -n "${SUDO_USER:-}" ]]; then
    record "agent-start" "SKIP" "user scope is unreachable under sudo; re-run: make smoke-test-user"
  elif [[ ! -x "$HOME/.local/bin/agent-start" ]]; then
    record "agent-start" "WARN" "$HOME/.local/bin/agent-start missing — run: make apply CHUNK=agents NOKEY=1 NOSUDO=1"
  elif ! "$HOME/.local/bin/agent-start" --help &>/dev/null; then
    record "agent-start" "WARN" "agent-start --help failed: re-run make apply CHUNK=agents NOKEY=1 NOSUDO=1"
  else
    # --group auto and personal ask data-group: it answers on $HOME (0, or 4 where only the profile says personal),
    # and, in a HOME of its own, reads a scratch repository with a work_orgs remote as work
    _adg="$HOME/.local/libexec/agent-start/data-group"
    _adg_rc=0 _adg_probe=''
    "$_adg" --dir "$HOME" &>/dev/null || _adg_rc=$?
    if _adg_dir=$(mktemp -d 2>/dev/null); then
      if mkdir -p "$_adg_dir/.local/share/laptop-setup" &&
        printf '{"profile":"personal","work_orgs":["smoke-probe-org"]}\n' >"$_adg_dir/.local/share/laptop-setup/machine.json" &&
        git init -q "$_adg_dir/repo" &>/dev/null &&
        git -C "$_adg_dir/repo" remote add origin https://github.com/smoke-probe-org/x &>/dev/null; then
        _adg_probe=$(HOME="$_adg_dir" "$_adg" --dir "$_adg_dir/repo" 2>/dev/null) || _adg_probe="exit $?"
      fi
      rm -rf -- "$_adg_dir"
    fi
    if [[ "$_adg_rc" != 0 && "$_adg_rc" != 4 ]]; then
      record "agent-start" "WARN" "data-group (work or personal by folder) exits $_adg_rc: re-run make apply CHUNK=agents NOKEY=1 NOSUDO=1"
    elif [[ "$_adg_probe" != work ]]; then
      record "agent-start" "WARN" "data-group does not read a work repository as work (got '$_adg_probe'): re-run make apply CHUNK=agents NOKEY=1 NOSUDO=1"
    else
      record "agent-start" "PASS"
    fi
    unset _adg _adg_rc _adg_probe _adg_dir
  fi
fi
# swarm-gh-token (docs/agent-config.md), chunk agents: the read-only gh wrapper is deployed, and the review agents' token
# file, when present, is a private non-empty regular file. No file is "pending", not a failure: the vault has no token yet.
if [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  _sg_dir="$HOME/.config/laptop-setup/gh-review"
  _sg_file="$_sg_dir/gh-review-token"
  if [[ "$EUID" -eq 0 && -n "${SUDO_USER:-}" ]]; then
    record "swarm-gh-token" "SKIP" "user scope is unreachable under sudo; re-run: make smoke-test-user"
  elif [[ ! -x "$HOME/.local/bin/swarm-gh" ]]; then
    record "swarm-gh-token" "WARN" "$HOME/.local/bin/swarm-gh missing — run: make apply CHUNK=agents NOSUDO=1"
  elif [[ -L "$_sg_dir" ]]; then
    record "swarm-gh-token" "FAIL" "$_sg_dir is a symlink: remove it, then make apply CHUNK=agents NOSUDO=1"
  elif [[ ! -e "$_sg_file" && ! -L "$_sg_file" ]]; then
    if [[ "$_swarm_gh_on" == no ]]; then
      record "swarm-gh-token" "PASS" "not enabled on this profile (swarm_gh_token_enabled is off)"
    else
      record "swarm-gh-token" "PASS" "pending: no token in the vault (make gh-review-token, then make apply CHUNK=agents NOSUDO=1)"
    fi
  elif [[ -L "$_sg_file" || ! -f "$_sg_file" || ! -s "$_sg_file" ]]; then
    record "swarm-gh-token" "FAIL" "$_sg_file is a symlink, not a regular file, or empty: remove it, then make apply CHUNK=agents NOSUDO=1"
  else
    _sg_fm=$(stat -c '%a' "$_sg_file" 2>/dev/null || stat -f '%Lp' "$_sg_file" 2>/dev/null || echo '?')
    _sg_dm=$(stat -c '%a' "$_sg_dir" 2>/dev/null || stat -f '%Lp' "$_sg_dir" 2>/dev/null || echo '?')
    if [[ "$_sg_fm" != 600 || "$_sg_dm" != 700 ]]; then
      record "swarm-gh-token" "FAIL" "token file mode $_sg_fm and folder mode $_sg_dm, expected 600 and 700: make apply CHUNK=agents NOSUDO=1"
    else
      record "swarm-gh-token" "PASS"
    fi
    unset _sg_fm _sg_dm
  fi
  unset _sg_dir _sg_file
fi
# agent-swarm (docs/agent-swarm.md), chunk agents_swarm: with agent_swarm_enabled, deployed, runs, and the shipped example
# spec passes its syntax check, and with agent_swarm_ensure_enabled the ensure timer runs. Only WARN; the owner's own spec is
# agent-swarm status's to report.
if [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  _swarm_bin="$HOME/.local/bin/agent-swarm"
  _swarm_wait=''
  _swarm_ensure_loaded() { # the ensure timer (Linux) or LaunchAgent (macOS: com.<github user>.claude-agent-swarm-ensure) runs
    local plist label found=no
    if $IS_LINUX; then systemctl --user is-active --quiet agent-swarm-ensure.timer 2>/dev/null; return; fi
    # any user name's: a renamed one may leave a stale plist. ~/Library/LaunchAgents holds those of an earlier apply.
    for plist in "$HOME"/{.local/share/laptop-setup/launchd,Library/LaunchAgents}/com.*.claude-agent-swarm-ensure.plist; do
      [[ -f "$plist" ]] || continue
      found=yes; label=${plist##*/}; label=${label%.plist}
      if launchctl print "gui/$(id -u)/$label" &>/dev/null || launchctl print "user/$(id -u)/$label" &>/dev/null; then return 0; fi
    done
    # a plist on disk with no graphical login to load it waits for the next login, as launchd-agent.yml leaves it
    if [[ "$found" == yes ]] && ! launchctl print "gui/$(id -u)" &>/dev/null; then _swarm_wait="the ensure LaunchAgent loads at next login"; return 0; fi
    return 1
  }
  if [[ "$_swarm_on" != yes ]]; then
    record "agent-swarm" "PASS" "not applicable: agent_swarm_enabled is off"
  elif [[ "$EUID" -eq 0 && -n "${SUDO_USER:-}" ]]; then
    record "agent-swarm" "SKIP" "user scope is unreachable under sudo; re-run: make smoke-test-user"
  elif [[ ! -x "$_swarm_bin" ]]; then
    record "agent-swarm" "WARN" "$_swarm_bin missing — run: make apply CHUNK=agents_swarm NOSUDO=1"
  elif ! "$_swarm_bin" --help &>/dev/null; then
    record "agent-swarm" "WARN" "agent-swarm --help failed: re-run make apply CHUNK=agents_swarm NOSUDO=1"
  elif ! "$_swarm_bin" validate --syntax-only --spec "$HOME/.local/libexec/agent-swarm/example" &>/dev/null; then
    record "agent-swarm" "WARN" "the shipped example spec fails validation: re-run make apply CHUNK=agents_swarm NOSUDO=1"
  elif [[ "$_swarm_ensure_on" == yes ]] && ! _swarm_ensure_loaded; then
    if $IS_LINUX; then _swarm_what="agent-swarm-ensure.timer is not active"; else _swarm_what="the agent-swarm ensure LaunchAgent is not loaded"; fi
    record "agent-swarm" "WARN" "agent_swarm_ensure_enabled is on but $_swarm_what, so standing agents are not restarted: re-run make apply CHUNK=agents_swarm NOSUDO=1"
  else
    record "agent-swarm" "PASS" "$_swarm_wait"
  fi
  unset -f _swarm_ensure_loaded
  unset _swarm_bin _swarm_what _swarm_wait
fi
unset _swarm_on _swarm_gh_on _swarm_ensure_on
# delegate-cron (docs/delegate-cron.md), chunk delegate_cron: with delegate_cron_enabled, deployed and runs. Only WARN; whether the
# catalog is signed is the owner-todo step's (delegate-cron verify), not this check's.
if [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  _cron_bin="$HOME/.local/bin/delegate-cron"
  if [[ "$_cron_on" != yes ]]; then
    record "delegate-cron" "PASS" "not applicable: delegate_cron_enabled is off"
  elif [[ "$EUID" -eq 0 && -n "${SUDO_USER:-}" ]]; then
    record "delegate-cron" "SKIP" "user scope is unreachable under sudo; re-run: make smoke-test-user"
  elif [[ ! -x "$_cron_bin" ]]; then
    record "delegate-cron" "WARN" "$_cron_bin missing — run: make apply CHUNK=delegate_cron NOSUDO=1"
  elif ! "$_cron_bin" --help &>/dev/null; then
    record "delegate-cron" "WARN" "delegate-cron --help failed: re-run make apply CHUNK=delegate_cron NOSUDO=1"
  else
    # Linux: both timers active. macOS: both LaunchAgents loaded; plists on disk wait for the next login when no graphical session can load them.
    _cron_msg='' _cron_wait=''
    if $IS_LINUX; then
      { systemctl --user is-active --quiet delegate-cron.timer && systemctl --user is-active --quiet delegate-cron-watch.timer; } &>/dev/null ||
        _cron_msg="the tick or watcher timer is not active, or the user manager is unreachable (a stub that prints usage passes --help)"
    else
      for _cron_label in com.laptop-setup.delegate-cron com.laptop-setup.delegate-cron-watch; do
        launchctl print "gui/$(id -u)/$_cron_label" &>/dev/null && continue
        launchctl print "user/$(id -u)/$_cron_label" &>/dev/null && continue
        if [[ -f "$HOME/.local/share/laptop-setup/launchd/$_cron_label.plist" || -f "$HOME/Library/LaunchAgents/$_cron_label.plist" ]] &&
          ! launchctl print "gui/$(id -u)" &>/dev/null; then
          _cron_wait="LaunchAgent $_cron_label loads at next login"
        else
          _cron_msg="LaunchAgent $_cron_label is not loaded"
          break
        fi
      done
    fi
    if [[ -n "$_cron_msg" ]]; then
      record "delegate-cron" "WARN" "$_cron_msg: re-run make apply CHUNK=delegate_cron NOSUDO=1"
    else
      record "delegate-cron" "PASS" "$_cron_wait"
    fi
  fi
  unset _cron_bin _cron_msg _cron_wait _cron_label
fi
unset _cron_on
if [[ -d "$HOME/.claude-personal" ]]; then
  record "claude-retired-home" "WARN" "$HOME/.claude-personal is no longer managed (no 0700 tmpfiles rule); review and remove it"
fi

# The hourly sync keeps CLAUDE.md, AGENTS.md and GEMINI.md on laptop-setup main (roles/common/files/agent-config-sync.sh);
# "stale" means main changed agent roles (code, settings) since the last apply. User scope only: not in containers or
# under sudo, where the user's timer and launchd agent are not reachable.
if [[ "$_agent_sync" == yes && -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  _as_dir="$HOME/.config/laptop-setup/agent-sync"
  if [[ "$EUID" -eq 0 && -n "${SUDO_USER:-}" ]]; then
    record "agent-config-sync" "SKIP" "user scope is unreachable under sudo; re-run: make smoke-test-user"
  elif [[ ! -f "$_as_dir/sync.conf" ]] \
       || { $IS_LINUX && ! systemctl --user is-enabled laptop-agent-config-sync.timer &>/dev/null; } \
       || { ! $IS_LINUX && [[ ! -f "$HOME/.local/share/laptop-setup/launchd/com.laptop-setup.agent-config-sync.plist" ]]; }; then
    record "agent-config-sync" "WARN" "the hourly agent instruction sync is not set up — run: make apply CHUNK=agents NOKEY=1 NOSUDO=1"
  elif [[ ! -f "$_as_dir/status" ]]; then
    record "agent-config-sync" "WARN" "has not run yet (laptop-agent-config-sync)"
  elif [[ -n "$(find "$_as_dir/status" -mmin +1500 2>/dev/null)" ]]; then
    record "agent-config-sync" "WARN" "no run in a day: $(head -c 300 "$_as_dir/status")"
  else
    case $(head -c 300 "$_as_dir/status") in
      ok\ *) record "agent-config-sync" "PASS" ;;
      stale\ *) record "agent-config-sync" "WARN" "$(head -c 300 "$_as_dir/status") — run: make apply CHUNK=agents NOKEY=1 NOSUDO=1" ;;
      *) record "agent-config-sync" "FAIL" "$(head -c 300 "$_as_dir/status")" ;;
    esac
  fi
  unset _as_dir
fi
unset _agent_sync

# The opt-in unattended apply (roles/dotfiles/files/laptop-auto-apply.sh): set up, and its last run neither failed nor
# erred. User scope only, like agent-config-sync. Inside the job's own verify the run in progress is not judged.
if [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  _aa_dir="$HOME/.config/laptop-setup/auto-apply"
  if [[ "$_auto_apply" != yes ]]; then
    record "auto-apply" "PASS" "auto_apply_enabled is off"
  elif [[ "$EUID" -eq 0 && -n "${SUDO_USER:-}" ]]; then
    record "auto-apply" "SKIP" "user scope is unreachable under sudo; re-run: make smoke-test-user"
  elif [[ "${LAPTOP_AUTO_APPLY_RUNNING:-}" == 1 ]]; then
    record "auto-apply" "PASS" "checked from within its own run"
  elif [[ ! -f "$_aa_dir/auto-apply.conf" || ! -x "$HOME/.local/bin/laptop-auto-apply" ]] \
       || { $IS_LINUX && ! systemctl --user is-enabled laptop-auto-apply.timer &>/dev/null; } \
       || { ! $IS_LINUX && ! launchctl print "gui/$(id -u)/com.laptop-setup.auto-apply" &>/dev/null; }; then
    record "auto-apply" "WARN" "the unattended apply is not set up — run: make apply CHUNK=dotfiles NOSUDO=1"
  elif [[ ! -f "$_aa_dir/status" ]]; then
    record "auto-apply" "PASS" "has not run yet"
  elif [[ -n "$(find "$_aa_dir/status" -mmin +2880 2>/dev/null)" ]]; then
    record "auto-apply" "WARN" "no run in two days: $(head -c 300 "$_aa_dir/status")"
  else
    case $(head -c 300 "$_aa_dir/status") in
      failed\ *|error\ *) record "auto-apply" "FAIL" "$(head -c 300 "$_aa_dir/status") — logs: ~/.local/state/laptop-setup/auto-apply" ;;
      *)
        # A run that only ever skips (feature branch, local changes or commits) applies nothing
        if [[ ! -f "$_aa_dir/last-ok" ]]; then
          record "auto-apply" "WARN" "no ok run yet: $(head -c 300 "$_aa_dir/status")"
        elif [[ -n "$(find "$_aa_dir/last-ok" -mmin +2880 2>/dev/null)" ]]; then
          record "auto-apply" "WARN" "no ok run in two days: $(head -c 300 "$_aa_dir/status")"
        else
          record "auto-apply" "PASS"
        fi ;;
    esac
  fi
  unset _aa_dir
fi
unset _auto_apply

# agent-cred (roles/claude/tasks/agent_cred.yml, docs/agent-vault.md): the tool and the pinned bws are installed, and the
# read token is stored and works. SKIP until the owner has run `make agent-cred-setup` (exit 4) or while the keyring is
# locked (exit 3); neither is a fault of the install. It prints no secret. User scope only.
if [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  if [[ "$EUID" -eq 0 && -n "${SUDO_USER:-}" ]]; then
    record "agent-cred" "SKIP" "user scope is unreachable under sudo; re-run: make smoke-test-user"
  elif [[ ! -x "$HOME/.local/bin/agent-cred" ]]; then
    record "agent-cred" "SKIP" "not deployed here (chunk agents)"
  elif [[ ! -x "$HOME/.local/bin/bws" ]]; then
    # Not a FAIL: packages_install_binaries: false (make offline, CI containers) leaves bws out on purpose.
    record "agent-cred" "WARN" "bws is missing (binary downloads off, or: make apply CHUNK=agents NOKEY=1 NOSUDO=1)"
  else
    _ac_to=$(command -v timeout || command -v gtimeout || true)
    _ac_rc=0
    ${_ac_to:+$_ac_to 60} "$HOME/.local/bin/agent-cred" check &>/dev/null </dev/null || _ac_rc=$?
    case "$_ac_rc" in
      0) record "agent-cred" "PASS" ;;
      3) record "agent-cred" "SKIP" "keyring locked" ;;
      4) record "agent-cred" "SKIP" "no read token yet: the owner runs make agent-cred-setup" ;;
      *) record "agent-cred" "FAIL" "agent-cred check exited $_ac_rc" ;;
    esac
    unset _ac_to _ac_rc
  fi
fi

# Browser control by agents (roles/claude/tasks/browser.yml, docs/chrome.md). User scope only, like agent-config-sync:
# not in containers or under sudo.
#   browser-cli                 the managed playwright-cli wrapper opens about:blank headless in a session of its own
#                               (Linux only: on macOS a Chrome started as a child makes App Management blame its parent)
#   claude-in-chrome-default    no claude.ai home turned Claude in Chrome on for every session
#   chrome-native-hosts         no native messaging host new since the last one you accepted, and no recorded one changed
#   chrome-debug-port           no Chromium-family browser listens on a TCP port (remote debugging)
#   playwright-extension        no browser profile has the Playwright extension
#   agents-chrome-profile       the agents' Chrome profile exists once, holds the accounts its context wants and is the only
#                               one with Claude in Chrome (reads Local State and Preferences only; prints no address)
if [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  if [[ "$EUID" -eq 0 && -n "${SUDO_USER:-}" ]]; then
    for _bc in browser-cli claude-in-chrome-default chrome-native-hosts chrome-debug-port playwright-extension \
               agents-chrome-profile; do
      record "$_bc" "SKIP" "user scope is unreachable under sudo; re-run: make smoke-test-user"
    done
  else
    _bc_status=PASS _bc_detail=""
    _bc_to=$(command -v timeout || command -v gtimeout || true)
    _bc_bin=$(command -v playwright-cli || true)
    _bc_marker="$HOME/.config/laptop-setup/playwright-cli/INSTALL-INCOMPLETE"
    _bc_fail=FAIL; [[ -n "${MOLECULE_PROJECT_DIRECTORY:-}" ]] && _bc_fail=WARN
    if [[ "$_browser_cli" == no ]]; then
      _bc_detail="disabled in config (agents_browser_cli_enabled)"
    elif [[ ! -e "$_bc_chrome" ]]; then
      _bc_detail="not applicable (Chrome not installed)"
    elif [[ -f "$_bc_marker" ]]; then
      _bc_status=$_bc_fail _bc_detail="install incomplete, wrapper removed: $(head -c 200 "$_bc_marker")"
    elif [[ -z "$_bc_bin" ]]; then
      if [[ "$_browser_cli_dl" == no ]]; then _bc_detail="not installed: packages_install_binaries is off"
      else _bc_status=$_bc_fail _bc_detail="not installed — run: make apply CHUNK=agents NOKEY=1 NOSUDO=1"; fi
    elif [[ "$_bc_bin" != "$HOME/.local/bin/playwright-cli" ]]; then
      _bc_status=WARN _bc_detail="playwright-cli on PATH is $_bc_bin, not the managed wrapper ~/.local/bin/playwright-cli"
    elif ! $IS_LINUX; then
      # Chrome touches its own app bundle at launch, and macOS charges that to the process that started it (gtimeout
      # in the auto-apply job, tmux or the terminal otherwise): an App Management notice on every run, from anywhere
      # (docs/macos-prompts.md). The wrapper is checked above.
      _bc_detail="headless open not run on macOS: a Chrome started as a child raises an App Management notice (docs/macos-prompts.md)"
    elif [[ -z "$_bc_to" ]]; then
      _bc_status=WARN _bc_detail="timeout not available (install coreutils on macOS) — skipping the headless open"
    else
      _bc_session="smoke-$$-$RANDOM"
      _bc_dir=$(mktemp -d)
      # a fixed agent id, so the wrapper keeps this run's files in one scratch directory, removed below
      if _bc_out=$(cd "$_bc_dir" && CLAUDE_CODE_SESSION_ID=smoke-test CODEX_THREAD_ID=smoke-test "$_bc_to" 60 "$_bc_bin" -s="$_bc_session" open about:blank 2>&1); then
        _bc_out=""
      else
        _bc_status=$_bc_fail _bc_detail="headless open of about:blank failed: $(printf '%s' "$_bc_out" | tail -n 3 | tr '\n' ' ' | head -c 300)"
      fi
      # closes only this session, whatever the open did; close-all would end other agents' sessions
      (cd "$_bc_dir" && CLAUDE_CODE_SESSION_ID=smoke-test CODEX_THREAD_ID=smoke-test "$_bc_to" 30 "$_bc_bin" -s="$_bc_session" close &>/dev/null) || true
      rm -rf "$_bc_dir" "$HOME/.cache/playwright-cli/agents/smoketest"
    fi
    if [[ "$_bc_status" == PASS ]]; then record "browser-cli" "PASS" "$_bc_detail"
    else record "browser-cli" "$_bc_status" "$_bc_detail"; fi

    _bc_py=(python3 -I "$SCRIPT_DIR/../roles/claude/files/browser-guard.py")
    if [[ ! -f "${_bc_py[2]}" ]]; then  # a copy of this script run alone (Molecule's script module)
      for _bc in claude-in-chrome-default chrome-native-hosts playwright-extension agents-chrome-profile; do
        record "$_bc" "SKIP" "helper missing: ${_bc_py[2]}"
      done
    else
      _bc_homes=("${_bc_home1/#\~/$HOME}")
      $_bc_home2_off || _bc_homes+=("${_bc_home2/#\~/$HOME}")
      # a plain claude, the desktop app and IDEs use ~/.claude.json, seeded while the default home is ~/.claude
      [[ "${_bc_homes[0]%/}" == "$HOME/.claude" ]] && _bc_homes+=("$HOME")
      _bc_rc=0
      _bc_out=$("${_bc_py[@]}" cic "${_bc_homes[@]}" 2>/dev/null | tr '\n' ' ') || _bc_rc=$?
      if [[ -z "$_bc_out" && "$_bc_rc" != 0 ]]; then
        record "claude-in-chrome-default" "WARN" "the check did not run (browser-guard.py cic)"
      elif [[ -z "$_bc_out" ]]; then record "claude-in-chrome-default" "PASS"
      else record "claude-in-chrome-default" "WARN" "claudeInChromeDefaultEnabled is true in ${_bc_out% }: Claude in Chrome loads in every session there; turn it off in /config and use cper --chrome (docs/chrome.md)"; fi

      _bc_rc=0
      _bc_out=$("${_bc_py[@]}" hosts "$HOME/.config/laptop-setup/native-messaging-hosts.json" 2>/dev/null | head -n 5 | tr '\n' ';') || _bc_rc=$?
      if [[ -z "$_bc_out" && "$_bc_rc" != 0 ]]; then
        record "chrome-native-hosts" "WARN" "the check did not run (browser-guard.py hosts)"
      elif [[ -z "$_bc_out" ]]; then record "chrome-native-hosts" "PASS"
      else record "chrome-native-hosts" "WARN" "${_bc_out%;} — a native host runs outside Chrome's sandbox; only the owner accepts it (an agent reports it): after review, LAPTOP_BROWSER_HOSTS_ACCEPT=1 make apply CHUNK=agents NOKEY=1 NOSUDO=1 records it"; fi

      # the helper prints profiles holding the extension, ?folder for a browser folder it could not list, and here
      # =status for its exit status: no output is a clean check only when it ran
      _bc_out="" _bc_unread="" _bc_rc=""
      while IFS= read -r _bc_line; do
        case $_bc_line in
          \?*) _bc_unread+="${_bc_line#\?}; " ;;
          =*) _bc_rc=${_bc_line#=} ;;
          ?*) _bc_out+="$_bc_line; " ;;
        esac
      done < <({ "${_bc_py[@]}" extension 2>/dev/null | head -n 20; echo "=${PIPESTATUS[0]}"; })
      if [[ -n "$_bc_out" ]]; then
        record "playwright-extension" "WARN" "the Playwright extension (hands an agent the whole profile) is in: ${_bc_out%; } — remove it (docs/chrome.md)"
      elif [[ "$_bc_rc" != 0 ]]; then
        record "playwright-extension" "WARN" "the extension check did not run (browser-guard.py extension)"
      elif [[ -z "$_bc_unread" ]]; then record "playwright-extension" "PASS"
      elif ! $IS_LINUX && [[ "${LAPTOP_AUTO_APPLY_RUNNING:-}" == 1 ]]; then
        # as for agents-chrome-profile below: a launchd job cannot list other apps' data on macOS
        record "playwright-extension" "PASS" "not checked from the auto-apply job (macOS keeps browser data from background jobs): run make verify CHUNK=agents in a terminal"
      else record "playwright-extension" "WARN" "cannot list ${_bc_unread%; } to look for the Playwright extension"; fi

      # Google Chrome's own data directory only; the helper prints STATUS|DETAIL with counts and domains, no address
      if [[ ! -e "$_bc_chrome" ]]; then
        record "agents-chrome-profile" "PASS" "not applicable (Chrome not installed)"
      else
        if $IS_LINUX; then _bc_data="$HOME/.config/google-chrome"
        else _bc_data="$HOME/Library/Application Support/Google/Chrome"; fi
        _bc_out=$("${_bc_py[@]}" agents-profile "$_bc_data" "${_bc_agents_name:-Agents}" "${_bc_agents_context:-work}" \
          "${_bc_agents_domains:-}" 2>/dev/null | head -n 1 || true)
        # macOS keeps other apps' data from a launchd job, so the auto-apply job's verify cannot read Chrome's
        # (browser-guard.py agents-profile says permission denied): say so instead of failing every run; make verify
        # CHUNK=agents in a terminal still checks it. A corrupt Local State still warns.
        if ! $IS_LINUX && [[ "${LAPTOP_AUTO_APPLY_RUNNING:-}" == 1 && $_bc_out == "WARN|cannot read Chrome's Local State: permission denied" ]]
        then
          _bc_out="PASS|not checked from the auto-apply job (macOS keeps Chrome's data from background jobs): run make verify CHUNK=agents in a terminal"
        fi
        case $_bc_out in
          PASS\|*) record "agents-chrome-profile" "PASS" "${_bc_out#PASS|}" ;;
          # installing the extension by hand is the owner's step, when nothing else is wrong with the profile
          WARN\|*"— Claude in Chrome is not installed in it: install it by hand there (docs/chrome.md)")
            record "agents-chrome-profile" "WARN" "${_bc_out#WARN|} (owner step)" ;;
          WARN\|*) record "agents-chrome-profile" "WARN" "${_bc_out#WARN|}" ;;
          *) record "agents-chrome-profile" "WARN" "the profile check did not run (browser-guard.py agents-profile)" ;;
        esac
      fi
    fi

    if $IS_LINUX; then
      _bc_out=$(ss -ltnpH 2>/dev/null | grep -E 'users:\(\("(chrome|chromium|chromium-browse|msedge|brave|vivaldi-bin|opera)"' | awk '{print $4}' | head -n 5 | tr '\n' ' ' || true)
    else
      # browsers by exact process name (lsof +c 0 escapes spaces as \x20), or any process started with a debugging port
      _bc_dbg=$(ps -axww -o pid=,command= 2>/dev/null | awk '/--remote-debugging-port/ {print $1}' | tr '\n' ' ' || true)
      _bc_out=$(lsof +c 0 -nP -iTCP -sTCP:LISTEN 2>/dev/null | awk -v dbg=" $_bc_dbg" 'NR > 1 {
          name = $1; gsub(/\\x20/, " ", name)
          if (name ~ /^(Google Chrome( Beta| Canary| Dev)?|Chromium|Microsoft Edge( Beta| Dev| Canary)?|Brave Browser|Vivaldi|Opera|Arc)$/ \
              || index(dbg " ", " " $2 " ")) print name " " $9 }' | head -n 5 | tr '\n' ' ' || true)
    fi
    if ! command -v "$($IS_LINUX && echo ss || echo lsof)" >/dev/null 2>&1; then
      record "chrome-debug-port" "WARN" "the check did not run (no $($IS_LINUX && echo ss || echo lsof) to list listening ports)"
    elif [[ -z "$_bc_out" ]]; then record "chrome-debug-port" "PASS"
    else record "chrome-debug-port" "WARN" "a browser listens on ${_bc_out% } (remote debugging gives any local process the whole profile) — restart it without --remote-debugging-port"; fi
    unset _bc _bc_status _bc_detail _bc_to _bc_bin _bc_session _bc_dir _bc_out _bc_py _bc_homes _bc_marker _bc_fail _bc_dbg _bc_data
  fi
fi
unset _browser_cli _browser_cli_dl _bc_line _bc_unread _bc_rc _bc_home1 _bc_home2 _bc_home2_off _bc_chrome _bc_agents_name _bc_agents_context \
  _bc_agents_domains

# delegate (agent-baseline.md names it for every agent CLI) runs only the claude-skills marketplace clone's copy.
# User scope on this host only: a --container run does not see the host's home.
if [[ -z "$CONTAINER" ]] && ! $SYSTEM_ONLY; then
  _dlg_home=${_claude_home:-$HOME/.claude}
  _dlg_cli="${_dlg_home/#\~/$HOME}/plugins/marketplaces/claude-skills/skills/delegate/scripts/delegate-cli"
  if [[ "$EUID" -eq 0 && -n "${SUDO_USER:-}" ]]; then
    record "delegate-command" "SKIP" "user scope is unreachable under sudo; re-run: make smoke-test-user"
  elif [[ ! -x "$HOME/.local/bin/delegate" ]]; then
    record "delegate-command" "WARN" "$HOME/.local/bin/delegate missing — run: make apply CHUNK=agents NOKEY=1 NOSUDO=1"
  elif [[ ! -x "$_dlg_cli" ]]; then
    record "delegate-command" "WARN" "the claude-skills marketplace clone has no delegate-cli: start claude once to install it, or run claude plugin marketplace update claude-skills if it is old"
  elif ! "$HOME/.local/bin/delegate" --help &>/dev/null; then
    record "delegate-command" "FAIL" "delegate --help failed: $_dlg_cli"
  else
    record "delegate-command" "PASS"
  fi
  unset _dlg_cli _dlg_home
fi

# --- Notes repo (transcrypt-encrypted) ---
if [[ -d "$_notes_dir/.git" ]]; then
  record "notes-repo" "PASS"
  if command -v transcrypt &>/dev/null; then
    if (cd "$_notes_dir" && transcrypt --display) &>/dev/null; then
      # Spot-check: verify decryption actually works — if the password is wrong,
      # smudge-filtered files remain as encrypted blobs (non-text) in the working tree
      _any_text=false
      while IFS= read -r _f; do
        # grep -I: non-binary file with content (no file(1) dependency)
        if grep -qI . "$_notes_dir/$_f" 2>/dev/null; then
          _any_text=true; break
        fi
      done < <(git -C "$_notes_dir" ls-files 2>/dev/null)
      if $_any_text; then
        record "notes-transcrypt" "PASS"
      else
        record "notes-transcrypt" "FAIL" "transcrypt password incorrect or repo locked — no plaintext files found in working tree"
      fi
    else
      record "notes-transcrypt" "WARN" "repo exists but transcrypt not initialized (set vault_notes_transcrypt_password: make vault-edit)"
    fi
  else
    record "notes-transcrypt" "WARN" "transcrypt not installed"
  fi
else
  if $_notes_enabled; then
    record "notes-repo" "WARN" "notes repo not cloned — run 'make notes'"
  else
    record "notes-repo" "PASS" "notes disabled — set notes_enabled: true in config.yml to enable"
  fi
fi

# --- Wayland desktop tools (Linux only — not installed on macOS) ---
if $IS_LINUX; then
  # cliphist: clipboard history manager — exec wl-paste --watch cliphist store in sway config;
  # clipboard contents die with source app if this is missing
  if command -v cliphist &>/dev/null; then record "cliphist" "PASS"
  elif command -v sway &>/dev/null; then record "cliphist" "FAIL" "not found (clipboard history broken in sway — check desktop_sway_packages)"; fi
  # wl-paste/wl-copy (wl-clipboard): installed via desktop_sway_packages (sway desktop);
  # not present on non-sway Fedora. tmux copy-pipe benefits from it on any Wayland desktop,
  # so its absence on non-sway is a WARN rather than a hard failure.
  if command -v wl-paste &>/dev/null; then record "wl-paste" "PASS"
  elif [[ -n "${MOLECULE_PROJECT_DIRECTORY:-}" ]]; then
    record "wl-paste" "WARN" "not found (expected in molecule — desktop_sway_packages overridden to [] in converge)"
  elif ! command -v sway &>/dev/null; then
    record "wl-paste" "WARN" "not found (non-sway machine — wl-clipboard only required on Wayland/sway; see desktop_sway_packages)"
  else record "wl-paste" "FAIL" "not found (wl-clipboard missing — tmux clipboard chain and cliphist daemon broken)"; fi
  # swaylock config: deployed via desktop/tasks/main.yml copy task; without it swaylock
  # falls back to defaults (no show-failed-attempts, no indicator-caps-lock).
  # Guard on `command -v sway` (installed) rather than XDG_CURRENT_DESKTOP (active session)
  # so the FAIL is reachable from SSH/TTY.
  if command -v sway &>/dev/null; then
    if [[ -f "$HOME/.config/sway/config" ]]; then
      if grep -q 'Ansible managed' "$HOME/.config/sway/config"; then
        record "sway-config" "PASS"
        if grep -q 'swayidle' "$HOME/.config/sway/config"; then record "sway-idle-lock" "PASS"
        else record "sway-idle-lock" "FAIL" "swayidle not configured in sway config — screen will not lock; run: make apply CHUNK=desktop"; fi
      else record "sway-config" "WARN" "present but not Ansible-managed"; fi
    else
      record "sway-config" "FAIL" "$HOME/.config/sway/config not deployed — run: make apply CHUNK=desktop"
    fi
    if [[ -f "$HOME/.config/swaylock/config" ]]; then
      record "swaylock-config" "PASS"
    else
      record "swaylock-config" "FAIL" "$HOME/.config/swaylock/config not deployed — run: make apply CHUNK=desktop"
    fi
  fi
fi

# Chunk checks used by make verify (login_shell, distrobox). WARN, not FAIL, when absent: the chunk may be off.
if $IS_LINUX && [[ -z "$CONTAINER" ]]; then
  _login_shell=$(getent passwd "$USER" 2>/dev/null | cut -d: -f7 || true)
  if [[ "$_login_shell" == */zsh && ! -x "$_login_shell" ]]; then record "login-shell-zsh" "FAIL" "login shell $_login_shell is missing or not executable: logins will fail (reinstall zsh or undo login_shell)"
  elif [[ "$_login_shell" == */zsh ]]; then record "login-shell-zsh" "PASS"
  else record "login-shell-zsh" "WARN" "login shell is ${_login_shell:-unknown}, not zsh (login_shell chunk not applied)"; fi
  unset _login_shell
  if command -v podman >/dev/null 2>&1; then
    [[ "$_dbx_name" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || _dbx_name="fedora-dev"
    _dbx_state=$(podman inspect --format '{{.State.Status}}' "$_dbx_name" 2>/dev/null || true)
    if ! podman container exists "$_dbx_name" 2>/dev/null; then
      record "distrobox-container" "WARN" "container $_dbx_name not found (distrobox chunk not applied, or the vault is still empty)"
    elif [[ "$_dbx_state" == created || "$_dbx_state" == configured ]]; then
      record "distrobox-container" "WARN" "container $_dbx_name exists but never started (check: podman logs $_dbx_name; re-run make apply CHUNK=distrobox)"
    else record "distrobox-container" "PASS"; fi
    unset _dbx_name _dbx_state
  fi
fi

fi  # user-level checks

# ---- System-level checks (skipped with --user-only, --container, or macOS) ----

# CSB detection: mirrors csb_detect.yml -- both paths require the Red Hat internal CA cert:
# Fedora CSB: (FQDN ends in .csb OR fapolicyd installed) AND Red Hat internal CA cert present
# RHEL CSB: fapolicyd is installed AND Red Hat internal CA cert present
# The CA cert check prevents false-positives on machines that have fapolicyd
# installed manually without being on a Red Hat corporate network.
# Mirrors csb_detect.yml OR logic: any of the three RH CA cert files triggers.
CSB_HOST=false
_is_rhel=false
grep -qiE '^ID="?rhel"?' /etc/os-release 2>/dev/null && _is_rhel=true
_has_rh_cert=false
if [[ -f /etc/pki/ca-trust/source/anchors/2022-IT-Root-CA.pem ]] \
   || [[ -f /etc/pki/ca-trust/source/anchors/Eng-CA.crt ]] \
   || [[ -f /etc/pki/ca-trust/source/anchors/RH-IT-Root-CA.pem ]]; then
  _has_rh_cert=true
fi
if $_is_rhel; then
  # RHEL CSB: cert AND fapolicyd installed
  $_has_rh_cert && systemctl cat fapolicyd.service &>/dev/null && CSB_HOST=true
else
  # Fedora CSB: cert AND (FQDN ends in .csb OR fapolicyd installed)
  $_has_rh_cert && { [[ "$(hostname -f 2>/dev/null)" == *".csb" ]] || systemctl cat fapolicyd.service &>/dev/null; } && CSB_HOST=true
fi
unset _has_rh_cert

if ! $USER_ONLY && [[ -z "$CONTAINER" ]] && $IS_LINUX; then

  _csb_non_fedora=false  # CSB on RHEL (the only non-Fedora CSB platform)
  $CSB_HOST && ! grep -qiE '^ID=fedora' /etc/os-release 2>/dev/null && _csb_non_fedora=true

  # DNS-over-TLS: check config is deployed (not runtime negotiation — DoT is opportunistic so
  # +DNSOverTLS flag may be absent on port-853-blocked networks without indicating a problem)
  if [[ -f /etc/systemd/resolved.conf.d/99-dot.conf ]]; then
    _rs_out=$(resolvectl status 2>/dev/null || true)  # capture first: grep -q on a pipe can SIGPIPE under pipefail
    if grep -qE '\+DNSOverTLS' <<<"$_rs_out"; then
      record "dns-over-tls" "PASS"
    else record "dns-over-tls" "WARN" "config deployed but TLS not negotiated on this network (opportunistic — plain DNS in use)"; fi
  elif $CSB_HOST; then
    record "dns-over-tls" "PASS"  # 99-dot.conf intentionally not deployed on CSB (DHCP DNS in use)
  else record "dns-over-tls" "FAIL" "99-dot.conf not deployed — run: make apply CHUNK=sys_time_dns"; fi

  # DNSSEC: WARN-level observability check consistent with DoT "opportunistic" pattern
  if [[ -f /etc/systemd/resolved.conf.d/99-dot.conf ]]; then
    _dnssec_cfg=$(awk -F'=' '/^DNSSEC/{print $2}' /etc/systemd/resolved.conf.d/99-dot.conf 2>/dev/null | tr -d '[:space:]')
    # modern resolvectl prints DNSSEC=<mode>/<supported|unsupported>; older: "DNSSEC supported: yes"
    if grep -qE 'DNSSEC=(yes|allow-downgrade)/supported|DNSSEC supported: yes' <<<"$_rs_out"; then
      record "dnssec-active" "PASS"
    else record "dnssec-active" "WARN" "DNSSEC not active on current network (config: ${_dnssec_cfg:-unknown} — allow-downgrade tolerates this)"; fi
    unset _dnssec_cfg _rs_out
  fi

  # ptrace scope — read expected value from deployed config (system_ptrace_scope defaults to 1 per group_vars/all/vars.yml)
  _ptrace_expected=$(awk -F' *= *' '/^kernel\.yama\.ptrace_scope/{print $2}' /etc/sysctl.d/90-hardening.conf 2>/dev/null || true)
  _sysctl_check "kernel.yama.ptrace_scope" "${_ptrace_expected:-1}" "sysctl-ptrace-scope"

  # SELinux
  if command -v getenforce &>/dev/null; then
    se=$(getenforce 2>/dev/null || echo "?")
    if [[ "$se" == "Enforcing" ]]; then record "selinux" "PASS"
    else record "selinux" "FAIL" "$se, expected Enforcing — fix: make apply CHUNK=sys_baseline (sets enforcing now and in /etc/selinux/config)"; fi
  fi

  # Kernel lockdown (system_kernel_lockdown: '' in config.yml removes the param — silent skip then)
  if [[ -f /sys/kernel/security/lockdown ]]; then
    ld=$(<"/sys/kernel/security/lockdown")
    if grep -qE '\[integrity\]|\[confidentiality\]' <<< "$ld"; then
      # Secure Boot alone turns lockdown on, so an active mode does not prove the sys_lockdown chunk: also want its
      # lockdown= argument in the running kernel's command line (or, pending a reboot, in /etc/kernel/cmdline).
      # RHEL CSB (IT owns boot config) and hosts without grubby (Debian: the role sets no boot arguments) pass as before.
      _proc_cmd=" $(</proc/cmdline) "
      if [[ -z "$_lockdown_intended" ]] || $_csb_non_fedora || ! command -v grubby &>/dev/null \
         || [[ "$_proc_cmd" == *" lockdown=${_lockdown_intended} "* ]]; then
        record "kernel-lockdown" "PASS"
      elif [[ " $(cat /etc/kernel/cmdline 2>/dev/null) " == *" lockdown=${_lockdown_intended} "* ]]; then
        record "kernel-lockdown" "WARN" "active only through Secure Boot; lockdown=${_lockdown_intended} is set for the next boot (reboot pending)"
      else
        record "kernel-lockdown" "WARN" "active only through Secure Boot; lockdown=${_lockdown_intended} is not in the boot arguments — run: make apply CHUNK=sys_lockdown"
      fi
      unset _proc_cmd
    elif grep -q 'lockdown=' /etc/kernel/cmdline 2>/dev/null || \
         grep -q 'lockdown=' /proc/cmdline 2>/dev/null; then
      record "kernel-lockdown" "FAIL" "lockdown= in cmdline but not active in running kernel — machine not yet hardened; reboot required before this host is considered secure"
    elif [[ -n "$_lockdown_intended" ]]; then
      record "kernel-lockdown" "WARN" "lockdown= absent from /etc/kernel/cmdline but lockdown='${_lockdown_intended}' was intended — grubby may have failed silently; verify with: sudo grubby --info=DEFAULT"
    fi
    # Silent skip: lockdown= absent AND system_kernel_lockdown='' means intentionally disabled
    # (system_kernel_lockdown: '' in config.yml) or CSB (IT manages boot config)
  fi

  # Secure Boot (informational — not managed by Ansible, but critical to verify)
  # Upgraded to FAIL when lockdown is intended: without Secure Boot, kexec_file_load() is
  # unblocked in the pre-reboot window (root can load a kernel stripping all hardening params)
  # and physical access can strip lockdown= from the cmdline entirely.
  if command -v mokutil &>/dev/null; then
    if mokutil --sb-state 2>/dev/null | grep -q "SecureBoot enabled"; then record "secure-boot" "PASS"
    elif [[ -n "$_lockdown_intended" ]]; then
      record "secure-boot" "FAIL" "disabled — Secure Boot required when lockdown=${_lockdown_intended}: without it, kexec_file_load() is unblocked pre-reboot and physical access can strip lockdown= from cmdline; enable Secure Boot in firmware"
    else record "secure-boot" "WARN" "disabled — kernel lockdown weakened without Secure Boot chain of trust"; fi
  fi

  # LUKS disk encryption (informational — not managed by Ansible)
  # Prefer the root device's ancestry (a LUKS data disk must not vouch for an unencrypted root); fall back to any volume.
  _root_src=$(findmnt -n -o SOURCE / 2>/dev/null | sed 's/\[.*//' || true)
  if [[ "$_root_src" == /dev/* ]]; then _luks_fs=$(lsblk -s -n -o FSTYPE "$_root_src" 2>/dev/null || true)
  else _luks_fs=$(lsblk -n -o FSTYPE 2>/dev/null || true); fi
  unset _root_src
  if grep -q "crypto_LUKS" <<<"$_luks_fs"; then record "luks-encryption" "PASS"
  else record "luks-encryption" "WARN" "no LUKS volume under / found — full-disk encryption not confirmed"; fi
  # Stale rd.luks.key param: if cmdline references a keyfile but it doesn't exist on /boot,
  # that's a latent foothold — a keyfile dropped there unlocks LUKS without passphrase.
  # Form: rd.luks.key=[LUKS-UUID=]PATH[:KEYDEV] (systemd-cryptsetup-generator). A KEYDEV that is a mounted, unencrypted
  # filesystem (typically /boot itself) is the same foothold: FAIL with the file present, WARN without it (a keyslot for
  # it may remain). A KEYDEV that is not mounted (a USB key) or is encrypted is a separate key source: PASS.
  if grep -q 'rd.luks.key' /proc/cmdline 2>/dev/null; then
    _luks_state=PASS _luks_msg=""
    while IFS= read -r _lk; do
      _lk=${_lk#rd.luks.key=}
      _lk_dev="" _lk_mnt=""
      [[ "$_lk" == *:* ]] && { _lk_dev=${_lk#*:}; _lk=${_lk%%:*}; }
      [[ "$_lk" == *=* ]] && _lk=${_lk#*=}  # drop the LUKS-UUID= prefix, leaving the key path
      if [[ -z "$_lk_dev" ]]; then
        [[ "$_luks_state" == PASS ]] && { _luks_state=WARN; _luks_msg="rd.luks.key in cmdline with no keyfile device suffix and no /boot/keyfile — key source unverified (an initramfs-embedded key is fine; check with lsinitrd); see system_remove_luks_key in default.config.yml before changing it"; }
        continue
      fi
      _lk_mnt=$(findmnt -n -o TARGET -S "$_lk_dev" 2>/dev/null | head -n 1 || true)
      [[ -n "$_lk_mnt" ]] || continue  # not mounted: a removable key device
      _lk_src=$(findmnt -n -o SOURCE -S "$_lk_dev" 2>/dev/null | head -n 1 || true)
      # Read all of lsblk first: grep -q exiting early would SIGPIPE it and pipefail would then fail the match.
      _lk_types=$(lsblk -s -n -o TYPE "$_lk_src" 2>/dev/null || true)
      grep -qx crypt <<<"$_lk_types" && continue  # keyfile on an encrypted volume
      if [[ -f "${_lk_mnt%/}/${_lk#/}" ]]; then
        _luks_state=FAIL _luks_msg="rd.luks.key keyfile ${_lk} exists on the unencrypted ${_lk_mnt} (${_lk_dev}) — anyone who can read that partition can unlock the disk"
      elif [[ "$_luks_state" != FAIL ]]; then
        _luks_state=WARN _luks_msg="rd.luks.key still points at keyfile ${_lk} on the unencrypted ${_lk_mnt} (${_lk_dev}); the file is absent, but a LUKS keyslot for it may remain, so a file written there would unlock the disk. Fix: sudo cryptsetup luksDump on the LUKS device (remove that key's slot with cryptsetup luksRemoveKey), then set system_remove_luks_key: true in config.yml and make apply CHUNK=sys_lockdown"
      fi
    done < <(grep -oE 'rd\.luks\.key=[^[:space:]]+' /proc/cmdline)
    if [[ -f /boot/keyfile ]]; then
      record "luks-no-keyfile" "FAIL" "rd.luks.key in cmdline AND /boot/keyfile exists — LUKS key exposed on unencrypted /boot"
    else
      record "luks-no-keyfile" "$_luks_state" "$_luks_msg"
    fi
    unset _luks_state _luks_msg _lk _lk_dev _lk_mnt _lk_src _lk_types
  fi

  _ssh_port=""  # empty so ${_ssh_port:-$_cfg_ssh_port} at the listeners check substitutes 722 on non-root runs
  # Firewall default zone = drop, SSH port open, tailscale0 in trusted zone
  if command -v firewall-cmd &>/dev/null; then
    _zone_rc=0
    zone=$(firewall-cmd --get-default-zone 2>&1) || _zone_rc=$?
    if [[ $_zone_rc -eq 0 ]]; then
    if [[ "$zone" == "drop" ]]; then record "firewall-zone" "PASS"
    elif $_csb_non_fedora; then record "firewall-zone" "WARN" "zone='$zone' — IT manages zone policy on RHEL CSB; drop zone not applied"
    else record "firewall-zone" "FAIL" "'$zone', expected 'drop'"; fi
    _primary_iface=$(ip route show default 2>/dev/null | awk '/default/{print $5; exit}') || _primary_iface=""
    if [[ -n "$_primary_iface" && "$zone" == "drop" ]]; then
      _iface_zone=$(firewall-cmd --get-zone-of-interface="$_primary_iface" 2>&1 || true)
      if [[ "$_iface_zone" == "drop" ]]; then
        record "firewall-primary-iface-zone" "PASS"
      elif [[ -z "$_iface_zone" ]]; then
        # No explicit zone: interface inherits default zone (already confirmed drop) — PASS
        record "firewall-primary-iface-zone" "PASS"
      else
        record "firewall-primary-iface-zone" "FAIL" \
          "$_primary_iface in zone '$_iface_zone', expected 'drop' — NIC may use FedoraWorkstation rules despite default zone being drop"
      fi
      unset _iface_zone
    fi
    unset _primary_iface
    if [[ "$EUID" -ne 0 ]]; then
      record "sshd-config-readable" "WARN" "skipped — /etc/ssh/sshd_config.d/ requires root (re-run with sudo for full sshd checks)"
    else
      # Verify sshd_config loads the drop-in directory (absent Include = drop-in deployed but never read)
      if grep -qE '^\s*Include\s+/etc/ssh/sshd_config\.d/' /etc/ssh/sshd_config 2>/dev/null; then record "sshd-include" "PASS"
      elif $_csb_non_fedora; then record "sshd-include" "WARN" "sshd drop-in not loaded on RHEL CSB — IT manages sshd_config"
      else record "sshd-include" "FAIL" "/etc/ssh/sshd_config missing Include /etc/ssh/sshd_config.d/*.conf — 00-hardening.conf not loaded; run: make apply CHUNK=sys_remote_access"; fi
      _ssh_port=$(grep -oP '^Port \K[0-9]+' /etc/ssh/sshd_config.d/00-hardening.conf 2>/dev/null || true)
      if [[ -n "$_ssh_port" && "$_ssh_port" == "$_cfg_ssh_port" && "$_ssh_port" -ne 22 ]]; then record "sshd-port" "PASS"
      elif $_csb_non_fedora; then record "sshd-port" "WARN" "sshd drop-in not deployed on RHEL CSB — IT manages sshd port (likely 22)"
      else record "sshd-port" "FAIL" "Port='${_ssh_port:-missing}' expected ssh_port ${_cfg_ssh_port} from config.yml (and not 22); run: make apply CHUNK=sys_remote_access (console/tmux, not over SSH)"; fi
      if [[ -n "$_ssh_port" ]] && command -v semanage &>/dev/null; then
        # Read all of semanage first: grep -q exiting early would SIGPIPE it and pipefail would then fail the match.
        _se_ports=$(semanage port -l 2>/dev/null || true)
        if grep -qE "ssh_port_t.*\b${_ssh_port}\b" <<<"$_se_ports"; then record "selinux-ssh-port" "PASS"
        else record "selinux-ssh-port" "FAIL" "port ${_ssh_port} not labeled ssh_port_t — sshd cannot bind"; fi
      fi
      if [[ -n "$_ssh_port" ]]; then
        if ! command -v ss &>/dev/null; then record "sshd-port-bound" "WARN" "ss not installed — cannot verify sshd binding"
        elif ss -Htlpn "sport = :$_ssh_port" 2>/dev/null |
          awk -v port="$_ssh_port" '$4 ~ (":" port "$") && /\("sshd",pid=/ { found=1 } END { exit !found }'; then
          record "sshd-port-bound" "PASS"
        else record "sshd-port-bound" "FAIL" "sshd not bound on port ${_ssh_port}"; fi
      fi
    fi
    if [[ "$zone" == "drop" ]]; then
      # Only check drop-zone-specific rules when the drop zone is actually active
      firewall_rule_check "firewall-ssh-port" "port ${_ssh_port:-$_cfg_ssh_port}/tcp not open in drop zone" \
        --zone=drop --query-port="${_ssh_port:-$_cfg_ssh_port}/tcp"
    elif $_csb_non_fedora; then record "firewall-ssh-port" "WARN" "skipped on RHEL CSB — drop zone not active (IT manages zones)"
    else record "firewall-ssh-port" "FAIL" "port ${_ssh_port:-$_cfg_ssh_port}/tcp not open in drop zone"; fi
    # Check permanent rule regardless of whether tailscale0 is up (catches post-snapshot regressions)
    firewall_rule_check "firewall-tailscale-permanent" "tailscale0 not in permanent trusted zone config" \
      --permanent --zone=trusted --query-interface=tailscale0
    if ip link show tailscale0 &>/dev/null; then
      ts_zone=$(firewall-cmd --get-zone-of-interface=tailscale0 2>&1 || true)
      if [[ "$ts_zone" == "trusted" ]]; then record "firewall-tailscale-zone" "PASS"
      else record "firewall-tailscale-zone" "FAIL" "tailscale0 in zone '$ts_zone', expected 'trusted'"; fi
    fi
    # wt0 (NetBird VPN) — same trusted-zone requirement as tailscale0, except on CSB
    # where IT's firewall role binds wt0 to its 'redhat' zone
    wt_expect="trusted"
    if $CSB_HOST && firewall-cmd --permanent --zone=redhat --query-interface=wt0 &>/dev/null; then
      wt_expect="redhat"
    fi
    _wt_rc=0
    firewall-cmd --permanent --zone="$wt_expect" --query-interface=wt0 &>/dev/null || _wt_rc=$?
    if [[ $_wt_rc -eq 0 ]]; then
      record "firewall-wt0-permanent" "PASS"
    elif [[ $_wt_rc -eq 253 ]]; then
      record "firewall-wt0-permanent" "WARN" "firewalld query requires root (authorization denied)"
    elif $CSB_HOST; then
      # nm.yml never moves wt0 on any CSB tier; IT's firewall role owns it
      record "firewall-wt0-permanent" "WARN" "wt0 in neither redhat nor trusted zone on CSB — playbook does not move wt0 there (IT manages zones)"
    else record "firewall-wt0-permanent" "FAIL" "wt0 not in permanent trusted zone config — NetBird peer traffic will be dropped (run: make apply CHUNK=sys_remote_access)"; fi
    unset _wt_rc
    if ip link show wt0 &>/dev/null; then
      wt_zone=$(firewall-cmd --get-zone-of-interface=wt0 2>&1 || true)
      if [[ "$wt_zone" == "$wt_expect" ]]; then record "firewall-wt0-zone" "PASS"
      elif $CSB_HOST && [[ "$wt_zone" != "trusted" && "$wt_zone" != "redhat" ]]; then
        record "firewall-wt0-zone" "WARN" "wt0 in zone '$wt_zone' on CSB — playbook does not move wt0 there (IT manages zones)"
      else record "firewall-wt0-zone" "FAIL" "wt0 in zone '$wt_zone', expected '$wt_expect'"; fi
    fi
    # ICMP block-inversion must be enabled when drop zone is active
    if [[ "$zone" == "drop" ]]; then
      firewall_rule_check "firewall-icmp-inversion" "icmp-block-inversion not enabled in drop zone — NDP and PMTU discovery broken" \
        --zone=drop --query-icmp-block-inversion
    elif $_csb_non_fedora; then record "firewall-icmp-inversion" "WARN" "skipped on RHEL CSB — drop zone not active"
    else record "firewall-icmp-inversion" "FAIL" "icmp-block-inversion not enabled in drop zone"; fi
    # libvirt zone must not have ssh enabled (VMs could reach host sshd — lateral movement path)
    if firewall-cmd --info-zone=libvirt &>/dev/null; then
      _lv_rc=0
      firewall-cmd --zone=libvirt --query-service=ssh &>/dev/null || _lv_rc=$?
      if [[ $_lv_rc -eq 0 ]]; then
        record "firewall-libvirt-no-ssh" "FAIL" "ssh service in libvirt zone — VMs on virbr0 can reach host sshd"
      elif [[ $_lv_rc -eq 1 ]]; then record "firewall-libvirt-no-ssh" "PASS"
      elif [[ $_lv_rc -eq 253 ]]; then record "firewall-libvirt-no-ssh" "WARN" "firewalld query requires root (authorization denied)"
      else record "firewall-libvirt-no-ssh" "WARN" "firewalld query unavailable (rc=$_lv_rc)"; fi
      unset _lv_rc
    fi
    # FedoraWorkstation zone cleanup — broad port ranges and permissive services must be removed
    # A mid-play failure before the FedoraWorkstation cleanup tasks in firewall.yml leaves these rules
    # intact; any NIC later assigned to FedoraWorkstation would expose all high ports.
    if grep -qiE '^ID=fedora' /etc/os-release 2>/dev/null && ! $CSB_HOST; then
      _fw_ports_rc=0 _fw_svcs_rc=0
      _fw_ports=$(firewall-cmd --zone=FedoraWorkstation --list-ports 2>&1) || _fw_ports_rc=$?
      _fw_svcs=$(firewall-cmd --zone=FedoraWorkstation --list-services 2>&1) || _fw_svcs_rc=$?
      _fw_fail=false
      _fw_msgs=()
      if echo "$_fw_ports" | grep -qE '1025-65535/tcp'; then
        _fw_fail=true; _fw_msgs+=("1025-65535/tcp still open")
      fi
      if echo "$_fw_ports" | grep -qE '1025-65535/udp'; then
        _fw_fail=true; _fw_msgs+=("1025-65535/udp still open")
      fi
      for _svc in ssh dhcpv6-client samba-client; do
        if echo "$_fw_svcs" | grep -qw "$_svc"; then
          _fw_fail=true; _fw_msgs+=("service '$_svc' still present")
        fi
      done
      if [[ $_fw_ports_rc -eq 253 || $_fw_svcs_rc -eq 253 ]]; then
        record "firewall-fedora-workstation-cleanup" "WARN" "firewalld query requires root (authorization denied)"
      elif [[ $_fw_ports_rc -ne 0 || $_fw_svcs_rc -ne 0 ]]; then
        record "firewall-fedora-workstation-cleanup" "WARN" "firewalld zone query unavailable"
      elif $_fw_fail; then
        record "firewall-fedora-workstation-cleanup" "FAIL" \
          "FedoraWorkstation zone not hardened — ${_fw_msgs[*]}; run: make apply CHUNK=sys_remote_access"
      else
        record "firewall-fedora-workstation-cleanup" "PASS"
      fi
      unset _fw_ports _fw_svcs _fw_ports_rc _fw_svcs_rc _fw_fail _fw_msgs _svc
    fi
    else
      _fw_detail="firewalld default-zone query unavailable (rc=$_zone_rc)"
      [[ $_zone_rc -ne 253 ]] || _fw_detail="firewalld query requires root (authorization denied)"
      for _fw_check in firewall-zone firewall-ssh-port firewall-tailscale-permanent firewall-wt0-permanent firewall-icmp-inversion; do
        record "$_fw_check" "WARN" "$_fw_detail"
      done
      unset _fw_detail _fw_check
    fi
    unset _zone_rc
  else
    if grep -qiE '^ID=debian' /etc/os-release 2>/dev/null; then
      record "firewall-present" "WARN" "firewalld not installed on Debian — apt systems use nftables without firewalld; firewall checks skipped"
    else
      record "firewall-present" "FAIL" "firewall-cmd not found — firewalld not installed or not in PATH; all firewall checks skipped"
    fi
  fi
  # Verify sshd is enabled for reboot persistence — bound now but not enabled = reboot lockout
  if systemctl is-enabled sshd.service &>/dev/null; then record "sshd-enabled" "PASS"
  else record "sshd-enabled" "FAIL" "sshd.service not enabled — reboot will leave machine unreachable"; fi
  # Verify sshd.socket masked — prevents socket activation from reopening port 22
  # Note: systemctl is-masked is not a valid verb in systemd 259; use is-enabled.
  _ssh_sock=sshd.socket; command -v apt-get &>/dev/null && _ssh_sock=ssh.socket
  if systemctl cat "$_ssh_sock" &>/dev/null; then
    if [[ "$(systemctl is-enabled "$_ssh_sock" 2>/dev/null)" == "masked" ]]; then
      record "sshd-socket-masked" "PASS"
    elif $_csb_non_fedora; then
      record "sshd-socket-masked" "WARN" "$_ssh_sock not masked on RHEL CSB — IT manages sshd; port-722 drop-in not deployed"
    else
      record "sshd-socket-masked" "FAIL" "$_ssh_sock not masked — socket activation can reopen port 22, bypassing 00-hardening.conf"
    fi
  fi

  # tailscaled service state (Linux systemd — on macOS tailscale uses launchd, handled by connectivity check above)
  if systemctl is-active tailscaled &>/dev/null; then record "tailscaled-active" "PASS"
  else record "tailscaled-active" "WARN" "tailscaled not running"; fi
  if [[ "$(systemctl show tailscaled.service --property=LoadState --value 2>/dev/null)" == "not-found" ]]; then
    record "tailscaled-enabled" "SKIP" "tailscaled not installed"
  elif systemctl is-enabled tailscaled &>/dev/null; then record "tailscaled-enabled" "PASS"
  else record "tailscaled-enabled" "FAIL" "tailscaled not enabled (won't start on reboot, VPN tunnel lost)"; fi

  # USBGuard (verify both installed, active, and enabled)
  if ! $_usbguard_enabled; then
    _ug_active=$(systemctl is-active usbguard 2>/dev/null || true)
    _ug_enabled=$(systemctl is-enabled usbguard 2>/dev/null || true)
    # Some versions print no state for an absent unit. Confirm absence with the manager.
    if [[ -z "$_ug_enabled" ]] && [[ "$(systemctl show usbguard --property=LoadState --value 2>/dev/null)" == not-found ]]; then
      _ug_enabled=not-found
    fi
    _ug_status=FAIL
    if [[ "$_ug_active" == inactive && "$_ug_enabled" =~ ^(disabled|masked|not-found)$ ]]; then
      _ug_status=PASS
    fi
    for _ug_check in usbguard usbguard-implicit-policy usbguard-audit-backend usbguard-ipc-groups usbguard-yubikey-rule; do
      record "$_ug_check" "$_ug_status" "USBGuard requested off, service state: $_ug_active $_ug_enabled"
    done
    unset _ug_check _ug_active _ug_enabled _ug_status
  elif command -v usbguard &>/dev/null; then
    if systemctl is-active usbguard &>/dev/null && systemctl is-enabled usbguard &>/dev/null; then
      record "usbguard" "PASS"
    elif systemctl is-active usbguard &>/dev/null; then
      record "usbguard" "WARN" "usbguard active but not enabled (won't start on reboot)"
    else record "usbguard" "FAIL" "installed but usbguard.service not active"; fi
  elif grep -qiE '^ID=debian' /etc/os-release 2>/dev/null; then
    record "usbguard" "WARN" "skipped on Debian — Ansible USBGuard block is Fedora/RHEL-only (dnf/dnf5 required)"
  else record "usbguard" "FAIL" "not installed"; fi
  if $_usbguard_enabled && command -v usbguard &>/dev/null; then
    # usbguard-daemon.conf and rules.conf are mode 0600 root: unreadable != missing
    _ug_chk() { # name severity file pattern failmsg
      if [[ ! -r "$3" && "$EUID" -ne 0 ]]; then record "$1" "WARN" "skipped — $3 requires root"
      elif grep -q "$4" "$3" 2>/dev/null; then record "$1" "PASS"
      else record "$1" "$2" "$5"; fi
    }
    _ug_chk usbguard-implicit-policy FAIL /etc/usbguard/usbguard-daemon.conf '^ImplicitPolicyTarget=block' 'ImplicitPolicyTarget is not block — all unmatched devices may be allowed'
    _ug_chk usbguard-audit-backend FAIL /etc/usbguard/usbguard-daemon.conf '^AuditBackend=LinuxAudit' 'AuditBackend is not LinuxAudit — USBGuard events not forwarded to auditd'
    _ug_chk usbguard-ipc-groups FAIL /etc/usbguard/usbguard-daemon.conf '^IPCAllowedGroups=wheel' 'IPCAllowedGroups is not wheel — non-root users cannot manage USBGuard'
    _ug_chk usbguard-yubikey-rule FAIL /etc/usbguard/rules.conf '^allow id 1050:' 'YubiKey whitelist rule missing from rules.conf'
    unset -f _ug_chk
  fi

  # bpfman.socket enabled (socket-activated daemon — socket must be enabled for bpfman load/list to work)
  if $_bpfman_enabled && command -v bpfman &>/dev/null; then
    if systemctl is-enabled bpfman.socket &>/dev/null && systemctl is-active bpfman.socket &>/dev/null; then
      record "bpfman-socket" "PASS"
    elif systemctl is-enabled bpfman.socket &>/dev/null; then
      record "bpfman-socket" "WARN" "bpfman.socket enabled but not active (first client connect will start it)"
    else record "bpfman-socket" "FAIL" "bpfman.socket not enabled — bpfman load/list will fail at runtime"; fi
  elif $_bpfman_enabled && [[ "$profile" == "work" ]] && ! $CSB_HOST; then
    # bpfman is a work-profile package on non-CSB standard Fedora/RHEL — missing binary is a provisioning failure
    record "bpfman-install" "FAIL" "bpfman binary missing on work profile (expected because packages_bpfman_enabled is true) — re-run: make packages"
  fi  # bpfman absent on personal profile or CSB = expected — no record emitted

  # tc/strace/bpftool (work-profile only — guard on binary presence, emit nothing when absent)
  for _t in "tc:-V" "strace:--version" "bpftool:version"; do
    _tname="${_t%%:*}"; _targ="${_t#*:}"
    if command -v "$_tname" &>/dev/null; then
      # shellcheck disable=SC2086
      if exec_cmd "$_tname" $_targ &>/dev/null; then record "$_tname" "PASS"
      else record "$_tname" "FAIL" "$_tname binary present but $_targ failed"; fi
    fi
  done

  # auditd service enabled and running
  if systemctl is-active auditd &>/dev/null && systemctl is-enabled auditd &>/dev/null; then
    record "auditd-service" "PASS"
  else record "auditd-service" "FAIL" "auditd not active or not enabled"; fi

  # Crypto policy (skipped on CSB — IT may enforce FIPS/FUTURE; Ansible guard deliberately omits DEFAULT:NO-SHA1 there)
  if command -v update-crypto-policies &>/dev/null; then
    _cp=$(update-crypto-policies --show 2>/dev/null || echo "?")
    if [[ "$_cp" == "DEFAULT:NO-SHA1" ]]; then record "crypto-policy" "PASS"
    elif $CSB_HOST; then record "crypto-policy" "WARN" "skipped on CSB — policy is '$_cp' (IT-managed; DEFAULT:NO-SHA1 not applied)"
    else record "crypto-policy" "FAIL" "'$_cp', expected 'DEFAULT:NO-SHA1' (SHA1 accepted system-wide)"; fi
  fi

  # sshd hardening (verify key directives and value of MaxAuthTries ≤4)
  if [[ "$EUID" -ne 0 ]]; then
    record "sshd-hardening" "WARN" "skipped — /etc/ssh/sshd_config.d/ requires root"
    record "sshd-allowusers" "WARN" "skipped — requires root"
  else
    _max_auth=$(grep -oP '^MaxAuthTries \K[0-9]+' /etc/ssh/sshd_config.d/00-hardening.conf 2>/dev/null || echo "?")
    _bad_directive=""
    if [[ -f /etc/ssh/sshd_config.d/00-hardening.conf ]]; then
      while IFS=: read -r _f _d _p; do
        _p="${_p//\$_agent_fwd/$_agent_fwd}"  # heredoc is quoted; expand the one placeholder
        case "$_f" in
          P) grep -qP "^${_d} ${_p}([[:space:]]+#.*)?$" /etc/ssh/sshd_config.d/00-hardening.conf 2>/dev/null ;;
          *) grep -qE "^${_d} ${_p}([[:space:]]+#.*)?$" /etc/ssh/sshd_config.d/00-hardening.conf 2>/dev/null ;;
        esac || { _bad_directive="$_d"; break; }
      done <<'EOF'
q:PasswordAuthentication:no
q:KbdInteractiveAuthentication:no
q:PermitRootLogin:no
q:PermitEmptyPasswords:no
q:X11Forwarding:no
P:ClientAliveCountMax:[1-9][0-9]?
P:ClientAliveInterval:[1-9][0-9]*
q:TCPKeepAlive:no
q:LogLevel:VERBOSE
q:HostKeyAlgorithms:ssh-ed25519
q:PubkeyAuthentication:yes
q:AllowAgentForwarding:$_agent_fwd
P:AllowTcpForwarding:(no|local|remote|yes|all)
q:PermitUserEnvironment:no
P:MaxSessions:[1-9][0-9]*
q:MaxStartups:10:30:60
q:LoginGraceTime:30
q:HostbasedAuthentication:no
q:IgnoreRhosts:yes
q:GSSAPIAuthentication:no
q:AuthorizedKeysFile:\.ssh/authorized_keys
EOF
      [[ "$_max_auth" != "?" && "$_max_auth" -le 4 ]] || _bad_directive="${_bad_directive:-MaxAuthTries}"
    fi
    if [[ -z "$_bad_directive" && -f /etc/ssh/sshd_config.d/00-hardening.conf ]]; then
      record "sshd-hardening" "PASS"
    elif [[ -f /etc/ssh/sshd_config.d/00-hardening.conf ]]; then
      record "sshd-hardening" "FAIL" "${_bad_directive:-unknown} directive wrong or absent in sshd drop-in (MaxAuthTries=$_max_auth)"
    elif $_csb_non_fedora; then
      record "sshd-hardening" "WARN" "sshd drop-in not deployed on RHEL CSB — IT manages sshd; non-FIPS algorithms skipped"
    else record "sshd-hardening" "FAIL" "sshd drop-in not deployed"; fi
    # AllowUsers must contain the actual user — empty or 'root' would lock everyone out
    if [[ -f /etc/ssh/sshd_config.d/00-hardening.conf ]]; then
            _expected_user="${SUDO_USER:-${USER:-$(id -un)}}"
      # Template appends system_ssh_extra_allow_users after the primary user
      _allow_users=$(grep -oP '^AllowUsers \K.*' /etc/ssh/sshd_config.d/00-hardening.conf | sed 's/[[:space:]]*#.*//' || true)
      if [[ " $_allow_users " == *" $_expected_user "* ]]; then record "sshd-allowusers" "PASS"
      else record "sshd-allowusers" "FAIL" "AllowUsers='$_allow_users' does not include '$_expected_user'"; fi
      unset _allow_users _expected_user
    elif $CSB_HOST; then
      record "sshd-allowusers" "WARN" "sshd drop-in not deployed on CSB — IT manages sshd"
    else record "sshd-allowusers" "FAIL" "sshd drop-in not deployed"; fi
  fi
  # Ciphers, MACs, KexAlgorithms, and PubkeyAcceptedAlgorithms must be present and hardened in the drop-in
  if [[ "$EUID" -ne 0 ]]; then
    record "sshd-algorithms" "WARN" "skipped — /etc/ssh/sshd_config.d/ requires root"
  elif [[ -f /etc/ssh/sshd_config.d/00-hardening.conf ]]; then
    _bad_alg=""
    grep -qE '^Ciphers (aes256-gcm@openssh\.com,chacha20-poly1305@openssh\.com|chacha20-poly1305@openssh\.com,aes256-gcm@openssh\.com)([[:space:]]+#.*)?$' /etc/ssh/sshd_config.d/00-hardening.conf 2>/dev/null || _bad_alg="${_bad_alg:-Ciphers}"
    grep -qE '^MACs hmac-sha2-512-etm@openssh.com,hmac-sha2-256-etm@openssh.com([[:space:]]+#.*)?$' /etc/ssh/sshd_config.d/00-hardening.conf 2>/dev/null || _bad_alg="${_bad_alg:-MACs}"
    grep -qE '^KexAlgorithms.*(mlkem768x25519|curve25519)' /etc/ssh/sshd_config.d/00-hardening.conf 2>/dev/null || _bad_alg="${_bad_alg:-KexAlgorithms}"
    grep -q '^PubkeyAcceptedAlgorithms.*sk-ssh-ed25519@openssh.com' /etc/ssh/sshd_config.d/00-hardening.conf 2>/dev/null || _bad_alg="${_bad_alg:-PubkeyAcceptedAlgorithms}"
    if [[ -z "$_bad_alg" ]]; then record "sshd-algorithms" "PASS"
    else record "sshd-algorithms" "FAIL" "${_bad_alg} not hardened in sshd drop-in (check 00-hardening.conf)"; fi
  elif $_csb_non_fedora; then
    record "sshd-algorithms" "WARN" "sshd drop-in not deployed on RHEL CSB — IT manages sshd; FIPS rejects non-FIPS algorithms"
  else record "sshd-algorithms" "FAIL" "sshd drop-in not deployed"; fi

  # SSH Banner directive and /etc/issue.net content (NIST AC-8 login notice)
  if [[ "$EUID" -ne 0 ]]; then
    record "sshd-banner" "WARN" "skipped — /etc/ssh/sshd_config.d/ requires root"
  elif [[ -f /etc/ssh/sshd_config.d/00-hardening.conf ]]; then
    if $_csb_non_fedora; then
      if grep -q '^Banner ' /etc/ssh/sshd_config.d/00-hardening.conf 2>/dev/null; then
        record "sshd-banner" "WARN" "Banner directive present on CSB — IT manages SSH banner; may conflict with corporate policy"
      else record "sshd-banner" "PASS"; fi
    else
      if grep -q '^Banner /etc/issue.net$' /etc/ssh/sshd_config.d/00-hardening.conf 2>/dev/null; then
        if [[ -s /etc/issue.net ]]; then record "sshd-banner" "PASS"
        else record "sshd-banner" "FAIL" "Banner directive present but /etc/issue.net is empty — NIST AC-8 login notice not shown; run: make apply CHUNK=sys_baseline"; fi
      else record "sshd-banner" "FAIL" "Banner /etc/issue.net absent from sshd drop-in — NIST AC-8 login warning notice missing; run: make apply CHUNK=sys_remote_access"; fi
    fi
  elif $_csb_non_fedora; then
    record "sshd-banner" "WARN" "sshd drop-in not deployed on CSB — IT manages SSH banner"
  else record "sshd-banner" "FAIL" "sshd drop-in not deployed"; fi

  # auditd rules (verify immutability flag and sentinel watch rule)
  # RHEL CSB: skipped — IT manages audit rules via Satellite/SIEM pipeline
  # Fedora hybrid CSB: expect -e 1 (mutable) so CSB Ansible can reload rules without EPERM
  # Non-CSB: expect -e 2 (immutable) — rules locked until reboot
  if $_csb_non_fedora; then
    record "auditd-rules" "WARN" "skipped on RHEL CSB — audit rules managed by IT/SIEM pipeline"
  elif [[ $EUID -ne 0 && ! -r /etc/audit/rules.d/claude-code.rules ]]; then
    record "auditd-rules" "WARN" "needs root (re-run: sudo scripts/smoke-test.sh --system-only) — /etc/audit is unreadable"
  elif $CSB_HOST && grep -qiE '^ID=fedora' /etc/os-release 2>/dev/null && \
     grep -q '^-e 1' /etc/audit/rules.d/claude-code.rules 2>/dev/null && \
     grep -q ' -k claude-sensitive-write$' /etc/audit/rules.d/claude-code.rules 2>/dev/null; then
    record "auditd-rules" "PASS"
  elif grep -q '^-e 2' /etc/audit/rules.d/claude-code.rules 2>/dev/null && \
     grep -q ' -k claude-sensitive-write$' /etc/audit/rules.d/claude-code.rules 2>/dev/null; then
    record "auditd-rules" "PASS"
  else record "auditd-rules" "FAIL" "auditd rules not deployed, missing immutability flag (-e 2 on non-CSB, -e 1 on Fedora hybrid CSB), or sentinel rule absent"; fi
  # auditd kernel state: verify audit mode matches deployment (requires root/CAP_AUDIT_CONTROL)
  if $_csb_non_fedora; then
    record "auditd-immutable" "WARN" "skipped on RHEL CSB — IT manages audit enforcement mode"
  elif [[ $EUID -eq 0 ]]; then
    if $CSB_HOST && grep -qiE '^ID=fedora' /etc/os-release 2>/dev/null; then
      if auditctl -s 2>/dev/null | grep -q '^enabled 1'; then record "auditd-immutable" "PASS"
      else record "auditd-immutable" "WARN" "expected enabled 1 on Fedora hybrid CSB (may need reboot after initial deploy)"; fi
    else
      if auditctl -s 2>/dev/null | grep -q '^enabled 2'; then record "auditd-immutable" "PASS"
      else record "auditd-immutable" "WARN" "auditd not in immutable mode (may need reboot after initial deploy)"; fi
    fi
  else
    record "auditd-immutable" "WARN" "auditctl requires root to check kernel state; re-run as root to verify"
  fi
  # Auditd watch keys for new paths deployed by the system role (skipped on RHEL CSB — IT manages rules)
  if [[ $EUID -ne 0 && ! -r /etc/audit/rules.d/claude-code.rules ]]; then
    record "auditd-watches" "WARN" "needs root (re-run: sudo scripts/smoke-test.sh --system-only) — /etc/audit is unreadable"
  elif ! $CSB_HOST || grep -qiE '^ID=fedora' /etc/os-release 2>/dev/null; then
    for _key in power-config device-policy kernel-params kernel-modules logins kernel-module-load kernel-module-unload perm_mod bpfman-config crypto-policy user-mgmt aide-integrity mac-policy network-config; do
      case $_key in
        power-config) $_tlp_enabled || continue ;;
        device-policy) $_usbguard_enabled || continue ;;
        aide-integrity) $_aide_enabled || continue ;;
        bpfman-config) [[ "$profile" == "work" ]] || continue ;;
      esac
      if grep -q " -k ${_key}$" /etc/audit/rules.d/claude-code.rules 2>/dev/null; then
        record "auditd-watch-${_key}" "PASS"
      else record "auditd-watch-${_key}" "WARN" "watch key ${_key} missing from claude-code.rules"; fi
    done
  fi
  if [[ -f /etc/systemd/system/aide-check.timer ]]; then
    # AIDE monitoring of security-critical paths (exact entry at line start, as the lineinfile
    # tasks in roles/system/tasks/aide.yml write them; optional $ suffix is AIDE syntax)
    if [[ $EUID -ne 0 && ! -r /etc/aide.conf ]]; then
      record "aide-monitors" "WARN" "needs root (re-run: sudo scripts/smoke-test.sh --system-only) — /etc/aide.conf is unreadable"
    elif [[ -r /etc/aide.conf ]]; then
      _aide_paths=(/etc/ssh/sshd_config.d /etc/NetworkManager/conf.d /etc/systemd/resolved.conf.d /etc/systemd/logind.conf.d /etc/crypto-policies/config /etc/crypto-policies/policies /etc/selinux/config /etc/audit /etc/aide.conf /etc/sysctl.d /etc/kernel /etc/modprobe.d /etc/sudoers.d /etc/dconf /etc/systemd/journald.conf.d /etc/systemd/coredump.conf.d)
      [[ "$profile" != "work" ]] || _aide_paths+=(/etc/bpfman)
      ! $_usbguard_enabled || _aide_paths+=(/etc/usbguard)
      for _path in "${_aide_paths[@]}"; do
        label="aide-monitors-$(basename "$(dirname "$_path")")-$(basename "$_path")"
        if grep -qE "^${_path//./\\.}"'\$?[[:space:]]' /etc/aide.conf 2>/dev/null; then record "$label" "PASS"
        else record "$label" "WARN" "$_path not found in /etc/aide.conf"; fi
      done
      unset _aide_paths
      if grep -qxE '!/etc/NetworkManager/system-connections[[:space:]]*' /etc/aide.conf 2>/dev/null \
         && ! grep -qE '^/etc/NetworkManager/system-connections[[:space:]]' /etc/aide.conf 2>/dev/null; then
        record "aide-nm-connections-excluded" "PASS"
      else record "aide-nm-connections-excluded" "WARN" "/etc/aide.conf must exclude (!) /etc/NetworkManager/system-connections and not monitor it — run: make apply CHUNK=sys_optional"; fi
    else record "aide-not-configured" "WARN" "/etc/aide.conf absent — set system_aide_enabled: true in config.yml, then run: make apply CHUNK=sys_optional (the run builds the baseline at its end)"; fi
    # TLP paths only added to aide.conf when TLP is enabled (system_tlp_enabled=true opts in)
    if [[ -f /etc/tlp.conf ]]; then
      for _path in "/etc/tlp.d" "/etc/tlp.conf"; do
        label="aide-monitors-$(basename "$_path")"
        if [[ ! -r /etc/aide.conf ]]; then :  # already reported above as needs-root
        elif grep -qE "^${_path//./\\.}"'[[:space:]]' /etc/aide.conf 2>/dev/null; then record "$label" "PASS"
        else record "$label" "WARN" "$_path not found in /etc/aide.conf — expected when system_tlp_enabled: true"; fi
      done
    fi
  fi

  # USB storage blacklist is conditional on system_disable_usb_storage (default: false)
  if $_disable_usb_storage; then
    if grep -q '^blacklist usb_storage' /etc/modprobe.d/hardening.conf 2>/dev/null && grep -q '^install usb_storage /bin/false' /etc/modprobe.d/hardening.conf 2>/dev/null; then
      record "usb-storage-blocked" "PASS"
    else record "usb-storage-blocked" "WARN" "usb_storage not kernel-blocked although system_disable_usb_storage: true — run: make apply CHUNK=sys_sysctl"; fi
  fi

  # coredump config — verify drop-in is deployed with Storage= and ProcessSizeMax= directives
  _cd=/etc/systemd/coredump.conf.d/coredump.conf
  if grep -q '^Storage=.' "$_cd" 2>/dev/null && grep -q '^ProcessSizeMax=.' "$_cd" 2>/dev/null; then record "coredump-configured" "PASS"
  else record "coredump-configured" "FAIL" "coredump drop-in missing, or Storage/ProcessSizeMax not set"; fi
  unset _cd

  # coredump security check — alert if ansible-playbook, gpg, or ssh-agent have coredumps
  # (these processes handle vault plaintext/SSH keys; their coredumps expose secrets)
  if command -v coredumpctl &>/dev/null; then
    # comm is truncated to 15 chars (ansible-playboo). -F COREDUMP_COMM lists the crashed processes' names (the last list column is SIZE).
    _cd_priv_dumps=$(coredumpctl list --no-pager --no-legend -F COREDUMP_COMM 2>/dev/null \
      | grep -cE '^(ansible-playbook|ansible-playboo|gpg|gpg-agent|ssh-agent)$' || true)
    if [[ "$_cd_priv_dumps" -eq 0 && "$EUID" -ne 0 ]]; then
      record "coredump-no-vault-process-dumps" "WARN" "none visible, but coredumpctl lists only readable dumps as non-root (re-run with sudo)"
    elif [[ "$_cd_priv_dumps" -eq 0 ]]; then
      record "coredump-no-vault-process-dumps" "PASS" "no ansible-playbook/gpg/ssh-agent coredumps found"
    else
      record "coredump-no-vault-process-dumps" "FAIL" \
        "$_cd_priv_dumps coredump(s) from privileged process(es) found — may contain vault plaintext or SSH keys; remove them (journalctl --vacuum / delete files under /var/lib/systemd/coredump) before proceeding"
    fi
    unset _cd_priv_dumps
  else
    record "coredump-no-vault-process-dumps" "WARN" "coredumpctl not available — cannot audit for vault-process coredumps"
  fi

  # journald persistent storage (verify Storage=persistent, not just file existence)
  # Skipped on RHEL CSB only (role guard: not csb_rhel); hybrid Fedora CSB applies the drop-in
  if grep -q '^Storage=persistent' /etc/systemd/journald.conf.d/99-hardening.conf 2>/dev/null; then
    record "journald-persistent" "PASS"
  elif $_csb_non_fedora; then record "journald-persistent" "WARN" "skipped on RHEL CSB — journald config not deployed (IT may forward to SIEM; Ansible guard intentional)"
  else record "journald-persistent" "FAIL" "journald Storage=persistent not configured — run: make apply CHUNK=sys_baseline"; fi
  if grep -q '^SystemMaxUse=4G' /etc/systemd/journald.conf.d/99-hardening.conf 2>/dev/null; then
    record "journald-maxuse" "PASS"
  elif $_csb_non_fedora; then record "journald-maxuse" "WARN" "skipped on RHEL CSB — journald config not deployed (IT may forward to SIEM; Ansible guard intentional)"
  else record "journald-maxuse" "FAIL" "journald SystemMaxUse=4G not configured — run: make apply CHUNK=sys_baseline"; fi

  # bluetooth: masked when system_disable_bluetooth: true (default); skip check when intentionally enabled
  if $_disable_bluetooth && ! $_csb_non_fedora; then
    if [[ "$(systemctl is-enabled bluetooth.service 2>/dev/null)" == 'masked' ]]; then
      record 'bluetooth-masked' 'PASS'
    else
      record 'bluetooth-masked' 'FAIL' 'bluetooth.service not masked — run: make apply CHUNK=sys_baseline (or set system_disable_bluetooth: false to allow bluetooth)'
    fi
  fi

  # cups-browsed: masked when system_disable_printing: true; disabled-but-unmasked when printing enabled
  # (CVE-2024-47176 risk only when running; disabled = not auto-starting = acceptable in printing-enabled mode)
  _cups_browsed_state=$(systemctl is-enabled cups-browsed.service 2>/dev/null || true)
  if [[ "$_cups_browsed_state" == "masked" ]]; then record "cups-browsed-masked" "PASS"
  elif [[ -z "$_cups_browsed_state" || "$_cups_browsed_state" == "not-found" ]] && grep -qiE '^ID=debian' /etc/os-release 2>/dev/null; then
    record "cups-browsed-masked" "WARN" "cups-browsed not installed on Debian (cups-filters absent) — no CVE-2024-47176 exposure"
  elif [[ "$_cups_browsed_state" == "disabled" || "$_cups_browsed_state" == "static" ]]; then
    record "cups-browsed-masked" "WARN" "cups-browsed not masked (state: '$_cups_browsed_state') — not running; confirm system_disable_printing: false is intentional (CVE-2024-47176 if started)"
  else record "cups-browsed-masked" "FAIL" "cups-browsed state '$_cups_browsed_state' (CVE-2024-47176 RCE vector — mask with system_disable_printing: true or verify it is not running)"; fi
  unset _cups_browsed_state

  # cups.service/socket/path: both disabled+masked (system_disable_printing: true) and
  # enabled+unmasked (system_disable_printing: false) are valid; flag inconsistent mixed states
  _cups_svc=$(systemctl is-enabled cups.service 2>/dev/null || true)
  _cups_sock=$(systemctl is-enabled cups.socket 2>/dev/null || true)
  _cups_path=$(systemctl is-enabled cups.path 2>/dev/null || true)
  if [[ "$_cups_svc" == "disabled" && "$_cups_sock" == "masked" && "$_cups_path" == "masked" ]]; then
    record "cups-printing" "PASS" "cups disabled + socket/path masked (system_disable_printing: true)"
  elif [[ "$_cups_svc" == "enabled" && "$_cups_sock" != "masked" && "$_cups_path" != "masked" ]]; then
    record "cups-printing" "PASS" "cups enabled (system_disable_printing: false — set true to harden)"
  else record "cups-printing" "WARN" "cups in mixed state (service: '$_cups_svc', socket: '$_cups_sock', path: '$_cups_path') — re-run make apply CHUNK=sys_baseline"; fi
  unset _cups_svc _cups_sock _cups_path

  # avahi-daemon masked (or intentionally enabled via system_disable_avahi: false)
  _avahi_state=$(systemctl is-enabled avahi-daemon.service 2>/dev/null || true)
  if [[ "$_avahi_state" == "masked" ]]; then record "avahi-masked" "PASS"
  elif [[ "$_avahi_state" == "enabled" || "$_avahi_state" == "static" ]]; then
    record "avahi-masked" "WARN" "avahi enabled (state: $_avahi_state) — confirm system_disable_avahi: false is intentional"
  else record "avahi-masked" "FAIL" "not masked (state: $_avahi_state) — mDNS service discovery leakage risk"; fi
  unset _avahi_state
  _avahi_sock=$(systemctl is-enabled avahi-daemon.socket 2>/dev/null || true)
  if [[ "$_avahi_sock" == "masked" ]]; then record "avahi-socket-masked" "PASS"
  elif [[ "$_avahi_sock" == "enabled" || "$_avahi_sock" == "static" ]]; then
    record "avahi-socket-masked" "WARN" "avahi-daemon.socket enabled (state: $_avahi_sock) — confirm system_disable_avahi: false is intentional"
  else record "avahi-socket-masked" "FAIL" "avahi-daemon.socket not masked (state: $_avahi_sock) — mDNS port 5353 may be open"; fi
  unset _avahi_sock
  # passim masked (fwupd dependency — unauthenticated HTTP on 0.0.0.0:27500 reachable via Tailscale trusted zone)
  _passim_state=$(systemctl is-enabled passim.service 2>/dev/null || true)
  if [[ "$_passim_state" == "masked" ]]; then record "passim-masked" "PASS"
  elif [[ -z "$_passim_state" || "$_passim_state" == "not-found" ]]; then record "passim-masked" "WARN" "passim unit not found — package not installed (no port-27500 exposure)"
  elif $_csb_non_fedora; then record "passim-masked" "WARN" "passim masking skipped on RHEL CSB (state: $_passim_state) — IT manages fwupd/firmware; Ansible not csb_rhel gate"
  else record "passim-masked" "FAIL" "not masked (state: $_passim_state) — unauthenticated HTTP server on 0.0.0.0:27500"; fi
  unset _passim_state

  # ModemManager masked when no WWAN interfaces present (covert cellular modem guard)
  _mm_state=$(systemctl is-enabled ModemManager.service 2>/dev/null || true)
  _has_wwan=false
  for _interface in /sys/class/net/wwan*; do
    if [[ -e "$_interface" ]]; then _has_wwan=true; break; fi
  done
  unset _interface
  if [[ "$_has_wwan" == "true" ]]; then
    record "modemmanager-masked" "WARN" "ModemManager not checked — WWAN interface detected (modem may be in use)"
  elif [[ "$_mm_state" == "masked" ]]; then record "modemmanager-masked" "PASS"
  elif [[ -z "$_mm_state" || "$_mm_state" == "not-found" ]]; then record "modemmanager-masked" "SKIP" "ModemManager unit not found — package not installed (no cellular modem exposure)"
  elif $_csb_non_fedora; then record "modemmanager-masked" "WARN" "ModemManager masking skipped on RHEL CSB (state: $_mm_state) — IT manages modem policy"
  else record "modemmanager-masked" "FAIL" "ModemManager not masked (state: '$_mm_state') — covert cellular modem access risk; run: systemctl mask --force ModemManager.service"; fi
  unset _mm_state _has_wwan

  # NFS server and rpcbind masked (CIS 2.2.7 — workstation must not run an NFS server)
  for _unit in \
    'nfs-server.service:nfs-server-masked:nfs-server.service not masked (workstation should not serve NFS, CIS 2.2.7)' \
    'rpcbind.service:rpcbind-masked:rpcbind.service not masked (required by nfs-server; mask both per CIS 2.2.7)' \
    'rpcbind.socket:rpcbind-socket-masked:rpcbind.socket not masked — socket activation can start rpcbind (CIS 2.2.7)'; do
    _u_svc="${_unit%%:*}"; _rest="${_unit#*:}"; _u_key="${_rest%%:*}"; _u_msg="${_rest#*:}"
    if ! $_mask_nfs; then record "$_u_key" 'SKIP' "system_mask_nfs_server: false in config.yml"
    elif $_csb_non_fedora; then record "$_u_key" 'SKIP' "RHEL CSB — IT manages service masking"
    elif [[ "$(systemctl is-enabled "$_u_svc" 2>/dev/null)" == 'masked' ]]; then record "$_u_key" 'PASS'
    else record "$_u_key" 'FAIL' "$_u_msg"; fi
  done
  unset _unit _u_svc _rest _u_key _u_msg

  # iSCSI initiator masked (CIS 2.3.x — workstation must not act as iSCSI initiator; DNF hosts only)
  if command -v rpm &>/dev/null; then
    for _unit in \
      'iscsid.service:iscsid-masked:iscsid.service not masked — iSCSI initiator daemon can be started (CIS 2.3.x)' \
      'iscsid.socket:iscsid-socket-masked:iscsid.socket not masked — socket activation can start iscsid (CIS 2.3.x)'; do
      _u_svc="${_unit%%:*}"; _rest="${_unit#*:}"; _u_key="${_rest%%:*}"; _u_msg="${_rest#*:}"
      if ! $_mask_iscsi; then record "$_u_key" 'SKIP' "system_mask_iscsi: false in config.yml"
      elif $_csb_non_fedora; then record "$_u_key" 'SKIP' "RHEL CSB — IT manages service masking"
      elif [[ "$(systemctl is-enabled "$_u_svc" 2>/dev/null)" == 'masked' ]]; then record "$_u_key" 'PASS'
      else record "$_u_key" 'FAIL' "$_u_msg"; fi
    done
    unset _unit _u_svc _rest _u_key _u_msg
  fi
  # Cockpit web console masked (or intentionally enabled via system_enable_cockpit: true)
  _ck_svc=$(systemctl is-enabled cockpit.service 2>/dev/null || true)
  if [[ "$_ck_svc" == "masked" ]]; then record "cockpit-service-masked" "PASS"
  elif systemctl is-active cockpit.service &>/dev/null; then
    record "cockpit-service-masked" "WARN" "cockpit.service active — confirm system_enable_cockpit: true is intentional (port 9090)"
  elif [[ -z "$_ck_svc" || "$_ck_svc" == "not-found" ]]; then record "cockpit-service-masked" "SKIP" "cockpit.service is not installed"
  else record "cockpit-service-masked" "FAIL" "cockpit.service not masked (state: $_ck_svc) — port 9090 reachable from Tailscale peers"; fi
  unset _ck_svc
  _ck_sock=$(systemctl is-enabled cockpit.socket 2>/dev/null || true)
  if [[ "$_ck_sock" == "masked" ]]; then record "cockpit-socket-masked" "PASS"
  elif systemctl is-active cockpit.socket &>/dev/null; then
    record "cockpit-socket-masked" "WARN" "cockpit.socket active — confirm system_enable_cockpit: true is intentional"
  elif [[ -z "$_ck_sock" || "$_ck_sock" == "not-found" ]]; then record "cockpit-socket-masked" "SKIP" "cockpit.socket is not installed"
  else record "cockpit-socket-masked" "FAIL" "cockpit.socket not masked (state: $_ck_sock) — web console activation possible"; fi
  unset _ck_sock

  # ABRT crash reporter services masked (redundant with systemd-coredump; skipped on RHEL CSB where IT manages via Satellite)
  if ! $CSB_HOST || grep -qiE '^ID=fedora' /etc/os-release 2>/dev/null; then
    for _abrt_svc in abrtd.service abrt-journal-core.service abrt-oops.service abrt-vmcore.service abrt-xorg.service; do
      _abrt_state=$(systemctl is-enabled "$_abrt_svc" 2>/dev/null || true)
      [[ -z "$_abrt_state" || "$_abrt_state" == "not-found" ]] && continue
      _abrt_base="${_abrt_svc%.service}"; _abrt_key="${_abrt_base}-masked"
      if [[ "$_abrt_state" == "masked" ]]; then record "$_abrt_key" "PASS"
      elif ! $_mask_abrt; then record "$_abrt_key" "SKIP" "system_mask_abrt: false in config.yml"
      else record "$_abrt_key" "FAIL" "$_abrt_svc not masked (state: $_abrt_state) — ABRT should be masked in favour of systemd-coredump"; fi
    done
    unset _abrt_svc _abrt_state _abrt_key _abrt_base
  fi

  # thermald: masked on non-Intel; enabled on Intel (Intel-only thermal daemon)
  if [[ -f /proc/cpuinfo ]] && grep -q 'GenuineIntel' /proc/cpuinfo 2>/dev/null; then
    _thermald_state="$(systemctl is-enabled thermald 2>/dev/null || true)"
    if [[ "$_thermald_state" == "masked" ]]; then
      record "thermald-unmasked-on-intel" "WARN" "thermald is masked on Intel hardware — run: make apply CHUNK=sys_baseline"
    elif [[ -z "$_thermald_state" || "$_thermald_state" == "not-found" ]]; then
      record "thermald-unmasked-on-intel" "WARN" "thermald service unavailable or unreadable on Intel hardware"
    else record "thermald-unmasked-on-intel" "PASS"; fi
    unset _thermald_state
  elif [[ -f /proc/cpuinfo ]]; then
    if [[ "$(systemctl is-enabled thermald 2>/dev/null)" == "masked" ]]; then
      record "thermald-masked" "PASS"
    else
      record "thermald-masked" "WARN" "thermald not masked on non-Intel hardware (exits immediately but wastes a unit slot)"
    fi
  fi

  # AIDE file integrity — only check if aide-check.timer is deployed (skips cleanly when AIDE disabled)
  if [[ -f /etc/systemd/system/aide-check.timer ]]; then
    if systemctl is-enabled aide-check.timer &>/dev/null && systemctl is-active aide-check.timer &>/dev/null; then
      record "aide-timer" "PASS"
    elif systemctl is-enabled aide-check.timer &>/dev/null; then
      record "aide-timer" "WARN" "timer enabled but not active (reboot or: systemctl start aide-check.timer)"
    else record "aide-timer" "WARN" "timer not enabled"; fi
    if [[ $EUID -ne 0 && ! -r /var/lib/aide ]]; then record "aide-db" "WARN" "needs root (re-run: sudo scripts/smoke-test.sh --system-only) — /var/lib/aide is unreadable"
    elif [[ -f /var/lib/aide/aide.db.gz ]]; then record "aide-db" "PASS"
    else record "aide-db" "$($_aide_enabled && echo FAIL || echo WARN)" "AIDE database not initialized (run: make apply CHUNK=sys_optional, which builds the baseline at its end)"; fi
    if grep -q '^RestrictAddressFamilies=none$' /etc/systemd/system/aide-check.service 2>/dev/null; then
      record "aide-service-no-network" "PASS"
    elif [[ -f /etc/systemd/system/aide-check.service ]]; then
      record "aide-service-no-network" "FAIL" "RestrictAddressFamilies=none missing from aide-check.service (AIDE can make network calls)"
    else record "aide-service-no-network" "WARN" "aide-check.service not deployed"; fi
  fi  # (AIDE not deployed — system_aide_enabled: false; checks skipped)

  # AIDE not deployed on a non-CSB dnf host: FAIL if system_aide_enabled is true, SKIP if disabled (setuid-scan.timer covers the setuid gap)
  if [[ ! -f /etc/systemd/system/aide-check.timer ]] && ! $_csb_non_fedora; then
    if grep -qiE '^ID="?(fedora|rhel|centos|rocky|almalinux)"?$' /etc/os-release 2>/dev/null; then
      if $_aide_enabled; then
        record "aide-disabled" "FAIL" "system_aide_enabled: true but AIDE not deployed — run: make apply CHUNK=sys_optional"
      else
        record "aide-disabled" "SKIP" "AIDE disabled (system_aide_enabled: false, the default); setuid-scan.timer covers the setuid gap"
      fi
    fi
  fi

  # aide-baseline (sys_optional verify): AIDE installed and its baseline built when system_aide_enabled; PASS when it is off or
  # not ours to manage (RHEL CSB, non-RPM hosts), so a correct apply can always pass it.
  if ! $_aide_enabled; then record "aide-baseline" "PASS" "not enabled (system_aide_enabled: false)"
  elif $_csb_non_fedora; then record "aide-baseline" "PASS" "RHEL CSB: IT manages AIDE"
  elif ! command -v rpm &>/dev/null; then record "aide-baseline" "PASS" "AIDE setup is DNF/RPM-only; nothing to verify here"
  elif ! rpm -q aide &>/dev/null; then record "aide-baseline" "FAIL" "system_aide_enabled: true but aide is not installed — run: make apply CHUNK=sys_optional"
  elif [[ $EUID -ne 0 && ! -r /var/lib/aide ]]; then record "aide-baseline" "WARN" "needs root (re-run: sudo scripts/smoke-test.sh --system-only) — /var/lib/aide is unreadable"
  elif [[ -f /var/lib/aide/aide.db.gz ]]; then record "aide-baseline" "PASS"
  else record "aide-baseline" "FAIL" "aide installed but no baseline /var/lib/aide/aide.db.gz — run: make apply CHUNK=sys_optional (it builds the baseline at its end)"; fi

  # Setuid binary scan timer
  if ! $_setuid_scan_enabled; then
    record "setuid-scan-timer" "PASS" "not applicable (disabled)"
  elif systemctl cat setuid-scan.timer &>/dev/null; then
    if systemctl is-enabled setuid-scan.timer &>/dev/null && systemctl is-active setuid-scan.timer &>/dev/null; then
      record "setuid-scan-timer" "PASS"
    elif systemctl is-enabled setuid-scan.timer &>/dev/null; then
      record "setuid-scan-timer" "WARN" "setuid-scan.timer enabled but not active (reboot or: systemctl start setuid-scan.timer)"
    else record "setuid-scan-timer" "WARN" "setuid-scan.timer not enabled"; fi
    if [[ "$EUID" -ne 0 ]]; then record "setuid-scan-baseline" "WARN" "skipped — /var/lib/setuid-scan is root-only (re-run with sudo)"
    elif [[ -f /var/lib/setuid-scan/baseline ]]; then record "setuid-scan-baseline" "PASS"
    else record "setuid-scan-baseline" "WARN" "setuid-scan baseline not yet created (timer has not fired; run: systemctl start setuid-scan.service)"; fi
  elif ! $_csb_non_fedora; then
    if grep -qiE '^ID="?(fedora|rhel|centos|rocky|almalinux)"?$' /etc/os-release 2>/dev/null; then
      record "setuid-scan-timer" "WARN" "setuid-scan.timer not deployed — setuid binary scan absent; run: make apply CHUNK=sys_optional (nothing is deployed while system_setuid_scan_enabled: false)"
    fi
  fi

  # Chrony NTS: first verify config, then verify actual NTS cookies established
  # (port 4460 is required for NTS-KE; may be blocked on CSB corporate networks)
  _chrony_conf="/etc/chrony.conf"
  [[ -f /etc/chrony/chrony.conf ]] && _chrony_conf="/etc/chrony/chrony.conf"
  # chronyc authdata is root-only ("501 Not authorised"); unprivileged runs cannot judge NTS.
  _chrony_authdata=$(chronyc -c authdata 2>&1 || true)
  _chrony_auth_denied=false
  [[ "$_chrony_authdata" == *"Not authorised"* ]] && _chrony_auth_denied=true
  if grep -qE '^(pool|server|peer).*\bnts\b' "$_chrony_conf" 2>/dev/null && $_chrony_auth_denied; then
    record "chrony-nts" "WARN" "NTS configured; authentication state needs root (run: sudo chronyc authdata)"
  elif grep -qE '^(pool|server|peer).*\bnts\b' "$_chrony_conf" 2>/dev/null; then
    if printf '%s\n' "$_chrony_authdata" | awk -F, '$9+0 > 0 {found=1} END {exit !found}'; then
      record "chrony-nts" "PASS"
    else record "chrony-nts" "WARN" "NTS configured but chronyc authdata shows no authenticated sources — time sync may have fallen back to unauthenticated pool (TCP 4460 blocked? run: chronyc authdata)"; fi
  elif $CSB_HOST; then record "chrony-nts" "WARN" "skipped on CSB — IT owns time sync; chrony.yml not run when csb_detected"
  else record "chrony-nts" "FAIL" "NTS not configured in chrony.conf"; fi
  # chrony-nts-active: verify the currently selected (*) reference source is NTS-authenticated.
  # The chrony-nts check above verifies cookies exist for any source; this check
  # specifically targets the selected source — if TCP 4460 is blocked after provisioning,
  # chrony silently falls back to the unauthenticated pool as its active reference while
  # potentially retaining stale cookies, so chrony-nts can PASS while this check WARNs.
  if ! $CSB_HOST && command -v chronyc &>/dev/null && ${_chrony_auth_denied:-false}; then
    record "chrony-nts-active" "WARN" "needs root to read chronyc authdata (run: sudo chronyc authdata)"
  elif ! $CSB_HOST && command -v chronyc &>/dev/null; then
    if _chrony_sources=$(chronyc -c sources 2>/dev/null); then
      _chrony_active=$(printf '%s\n' "$_chrony_sources" | awk -F, '$2 == "*" {print $3; exit}')
      if [[ -n "$_chrony_active" ]]; then
        if chronyc -c authdata 2>/dev/null | awk -F, -v s="$_chrony_active" '$1 == s && $9+0 > 0 {found=1} END {exit !found}'; then
          record "chrony-nts-active" "PASS"
        else
          record "chrony-nts-active" "WARN" \
            "active time source '$_chrony_active' not NTS-authenticated — chrony may have silently fallen back to unauthenticated pool (TCP 4460 blocked or NTS-KE failed); check: chronyc sources -v && chronyc authdata"
        fi
      else
        record "chrony-nts-active" "WARN" "chrony has no selected time source; check: chronyc sources -v"
      fi
    else
      record "chrony-nts-active" "FAIL" "cannot query chrony sources — daemon unavailable or access denied"
    fi
    unset _chrony_active _chrony_sources
  fi
  _chrony_svc="chronyd"
  grep -qiE '^ID=debian' /etc/os-release 2>/dev/null && _chrony_svc="chrony"
  if systemctl is-enabled "$_chrony_svc" &>/dev/null && systemctl is-active "$_chrony_svc" &>/dev/null; then
    record "chronyd-service" "PASS"
  elif systemctl is-enabled "$_chrony_svc" &>/dev/null; then
    record "chronyd-service" "FAIL" "$_chrony_svc enabled but not active (time sync required for FIDO2/TLS)"
  else record "chronyd-service" "FAIL" "$_chrony_svc not enabled or started (time sync absent = FIDO2/TLS breaks)"; fi
  unset _chrony_svc
  # fwupd firmware update daemon
  if systemctl is-enabled fwupd &>/dev/null; then record "fwupd-enabled" "PASS"
  else record "fwupd-enabled" "FAIL" "fwupd not enabled (firmware updates won't run automatically)"; fi
  # fwupd LVFS metadata refresh
  if systemctl is-active fwupd-refresh.timer &>/dev/null; then record "fwupd-refresh-timer" "PASS"
  else record "fwupd-refresh-timer" "FAIL" "fwupd-refresh.timer inactive — LVFS firmware metadata may be stale"; fi

  # pam_wheel.so
  if grep -qE '^auth.*required.*pam_wheel.so' /etc/pam.d/su 2>/dev/null; then record "pam-wheel" "PASS"
  elif grep -qiE '^ID=debian' /etc/os-release 2>/dev/null; then
    record "pam-wheel" "WARN" "skipped on Debian — 'sudo' group used instead of 'wheel'; pam_wheel.so not deployed by Ansible on apt systems"
  elif $_csb_non_fedora; then record "pam-wheel" "WARN" "skipped on RHEL CSB — IT manages pam_wheel.so via Satellite/SCAP"
  else record "pam-wheel" "FAIL" "su not restricted to wheel group"; fi

  # Root account locked (passwd -S root requires root — WARN not FAIL when non-root)
  if [[ "$EUID" -eq 0 ]]; then
    if passwd -S root 2>/dev/null | grep -qE '\bLK\b|\bL\b'; then record "root-locked" "PASS"
    else record "root-locked" "FAIL" "root account not locked"; fi
  else record "root-locked" "WARN" "skipped — passwd -S root requires root (run with sudo for full check)"; fi

  # authselect PAM features (verifies faillock/pwhistory are wired into PAM stack, not just configured)
  if command -v authselect &>/dev/null; then
    # Preserve the active profile; required features and PAM integrity are checked below.
    _authselect_profile=$(authselect current --raw 2>/dev/null || true)
    if [[ -n "$_authselect_profile" ]]; then record "authselect-profile" "PASS"
    elif $_csb_non_fedora; then
      record "authselect-profile" "WARN" "skipped on RHEL CSB — IT may use custom authselect profile via Satellite/IPA/SCAP; not required to be named sssd"
    else record "authselect-profile" "FAIL" "no active authselect profile (faillock/pwhistory may not wire correctly)"; fi
    if authselect is-feature-enabled with-faillock &>/dev/null; then record "authselect-faillock" "PASS"
    elif $_csb_non_fedora; then
      record "authselect-faillock" "WARN" "skipped on RHEL CSB — Ansible intentionally omits enable-feature on RHEL (IPA/SSSD owns PAM policy)"
    else record "authselect-faillock" "FAIL" "authselect with-faillock not enabled (faillock settings won't apply)"; fi
    if authselect is-feature-enabled with-pwhistory &>/dev/null; then record "authselect-pwhistory" "PASS"
    elif $_csb_non_fedora; then
      record "authselect-pwhistory" "WARN" "skipped on RHEL CSB — Ansible intentionally omits enable-feature on RHEL (IPA/SSSD owns PAM policy)"
    else record "authselect-pwhistory" "FAIL" "authselect with-pwhistory not enabled (history reuse won't enforce)"; fi
    # authselect check verifies actual PAM files match profile+features — is-feature-enabled only checks state file
    if authselect check &>/dev/null; then record "authselect-check" "PASS"
    elif $_csb_non_fedora; then record "authselect-check" "WARN" "skipped on RHEL CSB — IT manages PAM via IPA/SCAP; authselect check may detect intentional drift"
    else record "authselect-check" "FAIL" "authselect PAM files differ from the active profile — inspect authselect check"; fi
  fi

  # faillock.conf (deny and unlock_time as config.yml sets them (read above), else group_vars' 5 and 900; local_users_only for SSSD safety)
  # CSB RHEL: IPA/SSSD owns PAM policy; faillock.conf not written by Ansible — WARN not FAIL
  for _flk in \
    "^deny[[:space:]]*=[[:space:]]*${_flk_deny}[[:space:]]*(#.*)?\$|faillock-deny|faillock deny not set to ${_flk_deny}" \
    '^local_users_only|faillock-local-only|faillock missing local_users_only (SSSD double-lockout risk)' \
    "^unlock_time[[:space:]]*=[[:space:]]*${_flk_unlock}[[:space:]]*(#.*)?\$|faillock-unlock-time|faillock unlock_time not set to ${_flk_unlock}"; do
    _pat=${_flk%%|*}; _rest=${_flk#*|}; _key=${_rest%%|*}; _msg=${_rest#*|}
    if grep -qE "$_pat" /etc/security/faillock.conf 2>/dev/null; then record "$_key" "PASS"
    elif $_csb_non_fedora; then record "$_key" "WARN" "skipped on RHEL CSB — IT policy governs faillock thresholds"
    else record "$_key" "FAIL" "$_msg"; fi
  done
  unset _flk_deny _flk_unlock

  # pwquality.conf (minlen=14 + complexity settings — CIS 5.3.x)
  # CSB RHEL: IPA/SSSD owns password policy; pwquality.conf not written by Ansible — WARN not FAIL
  for _pwq in \
    '^minlen[[:space:]]*=[[:space:]]*14[[:space:]]*(#.*)?$|pwquality-minlen|pwquality minlen not set to 14' \
    '^dcredit[[:space:]]*=[[:space:]]*-1[[:space:]]*(#.*)?$|pwquality-dcredit|pwquality dcredit not set to -1' \
    '^ucredit[[:space:]]*=[[:space:]]*-1[[:space:]]*(#.*)?$|pwquality-ucredit|pwquality ucredit not set to -1' \
    '^lcredit[[:space:]]*=[[:space:]]*-1[[:space:]]*(#.*)?$|pwquality-lcredit|pwquality lcredit not set to -1' \
    '^ocredit[[:space:]]*=[[:space:]]*-1[[:space:]]*(#.*)?$|pwquality-ocredit|pwquality ocredit not set to -1' \
    '^difok[[:space:]]*=[[:space:]]*4[[:space:]]*(#.*)?$|pwquality-difok|pwquality difok not set to 4' \
    '^maxrepeat[[:space:]]*=[[:space:]]*3[[:space:]]*(#.*)?$|pwquality-maxrepeat|pwquality maxrepeat not set to 3' \
    '^enforce_for_root|pwquality-enforce-root|pwquality enforce_for_root not set (CIS 5.3.4)'; do
    _pat=${_pwq%%|*}; _rest=${_pwq#*|}; _key=${_rest%%|*}; _msg=${_rest#*|}
    if grep -qE "$_pat" /etc/security/pwquality.conf 2>/dev/null; then record "$_key" "PASS"
    elif $_csb_non_fedora; then record "$_key" "WARN" "skipped on RHEL CSB — IPA/SSSD owns PAM policy"
    else record "$_key" "FAIL" "$_msg"; fi
  done

  # sudoers hardening drop-in (mode 0440 — unreadable by non-root; WARN not FAIL)
  if [[ "$EUID" -eq 0 ]]; then
    if grep -qE '^Defaults(:!root)?[[:space:]]+(.*,[[:space:]]*)?use_pty([[:space:],]|$)' /etc/sudoers.d/99-hardening 2>/dev/null && \
       grep -qE '^Defaults[[:space:]].*logfile=' /etc/sudoers.d/99-hardening 2>/dev/null && \
       grep -qE '^Defaults(:!root)?[[:space:]]+umask=0?[0-7]*[2367]7\b' /etc/sudoers.d/99-hardening 2>/dev/null; then
      record "sudoers-hardening" "PASS"
    elif $_csb_non_fedora; then record "sudoers-hardening" "WARN" "skipped on RHEL CSB — IT manages sudoers; 99-hardening not deployed (not csb_rhel guard)"
    else record "sudoers-hardening" "FAIL" "sudoers hardening drop-in missing or incomplete"; fi
  else record "sudoers-hardening" "WARN" "skipped — /etc/sudoers.d/ is mode 0440 (run with sudo for full check)"; fi

  # pwhistory remember=24 + enforce_for_root (CIS 5.3.5) — skipped on RHEL CSB (IPA/SSSD owns PAM policy; pwhistory.conf not written)
  for _pwh in \
    '^remember[[:space:]]*=[[:space:]]*24[[:space:]]*(#.*)?$|pwhistory-remember|pwhistory remember not set to 24' \
    '^enforce_for_root|pwhistory-enforce-root|pwhistory enforce_for_root not set — root can reuse passwords despite remember=24 (CIS 5.3.5)'; do
    _pat="${_pwh%%|*}"; _rest="${_pwh#*|}"; _key="${_rest%%|*}"; _msg="${_rest#*|}"
    if grep -qE "$_pat" /etc/security/pwhistory.conf 2>/dev/null; then record "$_key" 'PASS'
    elif $_csb_non_fedora; then record "$_key" 'WARN' 'skipped on RHEL CSB — IPA/SSSD owns PAM policy; pwhistory.conf not written by Ansible'
    else record "$_key" 'FAIL' "$_msg"; fi
  done

  # yescrypt password hashing (CIS 5.3.6)
  # Skipped on RHEL CSB only (role guard: not csb_rhel) — IPA/SSSD + IT group policy governs there
  if grep -q '^ENCRYPT_METHOD YESCRYPT$' /etc/login.defs 2>/dev/null; then record "yescrypt" "PASS"
  elif grep -qiE '^ID=debian' /etc/os-release 2>/dev/null; then record "yescrypt" "WARN" "not set on Debian — role leaves Debian login.defs hashing unchanged"
  elif $_csb_non_fedora; then record "yescrypt" "WARN" "skipped on RHEL CSB — login.defs not modified; IPA/SSSD governs password policy"
  else record "yescrypt" "FAIL" "ENCRYPT_METHOD YESCRYPT not set in login.defs"; fi

  # yescrypt cost factor (CIS 5.4.1) — use $ to avoid prefix match against e.g. 50
  # Skipped on RHEL CSB only (role guard: not csb_rhel) — IPA/SSSD + IT group policy governs there
  if grep -qE '^YESCRYPT_COST_FACTOR 5$' /etc/login.defs 2>/dev/null; then record "yescrypt-cost" "PASS"
  elif grep -qiE '^ID=debian' /etc/os-release 2>/dev/null; then record "yescrypt-cost" "WARN" "not set on Debian — role leaves Debian login.defs hashing unchanged"
  elif $_csb_non_fedora; then record "yescrypt-cost" "WARN" "skipped on RHEL CSB — login.defs not modified; IPA/SSSD governs password policy"
  else record "yescrypt-cost" "FAIL" "YESCRYPT_COST_FACTOR 5 not set in login.defs"; fi

  # fprintd masked (prevents fingerprint from bypassing faillock; or intentionally enabled via system_disable_fingerprint: false)
  _fprintd_state=$(systemctl is-enabled fprintd.service 2>/dev/null || true)
  if [[ "$_fprintd_state" == "masked" ]]; then record "fprintd-masked" "PASS"
  elif [[ "$_fprintd_state" == "not-found" ]]; then
    record "fprintd-masked" "SKIP" "fprintd.service not installed (no fingerprint authentication)"
  elif $CSB_HOST; then
    record "fprintd-masked" "WARN" "fprintd masking skipped on CSB (state: $_fprintd_state) — IT manages fingerprint auth; Ansible not csb_detected gate"
  elif [[ "$_fprintd_state" == "enabled" || "$_fprintd_state" == "static" ]]; then
    record "fprintd-masked" "WARN" "fprintd.service enabled (state: $_fprintd_state) — confirm system_disable_fingerprint: false is intentional (faillock bypass risk)"
  else record "fprintd-masked" "FAIL" "fprintd.service not masked (state: $_fprintd_state) — fingerprint can bypass faillock"; fi
  unset _fprintd_state

  # resolv.conf points to systemd-resolved stub (required for split DNS/MagicDNS)
  # Skipped on RHEL CSB only (role guard: not csb_rhel) — NM/VPN manages resolv.conf there; Fedora hybrid enforces the symlink
  if [[ "$(readlink /etc/resolv.conf 2>/dev/null)" == "/run/systemd/resolve/stub-resolv.conf" ]]; then
    record "resolv-stub" "PASS"
  elif $_csb_non_fedora; then record "resolv-stub" "WARN" "skipped on RHEL CSB — NM/VPN manages resolv.conf on corporate networks"
  else record "resolv-stub" "FAIL" "resolv.conf not symlinked to stub-resolv.conf — Tailscale MagicDNS broken; fix: sudo ln -sf /run/systemd/resolve/stub-resolv.conf /etc/resolv.conf"; fi

  # systemd-resolved service must be active for stub socket at 127.0.0.53 to work
  if systemctl is-active systemd-resolved &>/dev/null; then record "systemd-resolved-active" "PASS"
  else record "systemd-resolved-active" "FAIL" "systemd-resolved.service not active — stub socket 127.0.0.53 down; fix: sudo systemctl enable --now systemd-resolved"; fi

  # cron.allow restricts cron to root only (CIS 5.1.8)
  # Skipped on RHEL CSB only — katello-agent, Insights client, and IT monitoring run cron jobs under
  # non-root system users; cron.allow=root-only would silently break those IT management jobs
  if [[ "$EUID" -ne 0 && ! -r /etc/cron.allow ]]; then record "cron-allow-root" "WARN" "skipped — /etc/cron.allow requires root to read"
  elif grep -qx 'root' /etc/cron.allow 2>/dev/null; then record "cron-allow-root" "PASS"
  elif $_csb_non_fedora; then record "cron-allow-root" "WARN" "skipped on RHEL CSB — IT monitoring agents use cron; cron.allow not restricted to root"
  else record "cron-allow-root" "FAIL" "/etc/cron.allow missing or not restricted to root (CIS 5.1.8)"; fi
  # at.allow restricts 'at' command to root only (CIS 5.1.9)
  if [[ "$EUID" -ne 0 && ! -r /etc/at.allow ]]; then record "at-allow-root" "WARN" "skipped — /etc/at.allow requires root to read"
  elif grep -qx 'root' /etc/at.allow 2>/dev/null; then record "at-allow-root" "PASS"
  elif $_csb_non_fedora; then record "at-allow-root" "WARN" "skipped on RHEL CSB — IT monitoring agents may use at; at.allow not restricted to root"
  else record "at-allow-root" "FAIL" "/etc/at.allow missing or not restricted to root (CIS 5.1.9)"; fi

  # splunk system account shell (CIS 5.6) — CSB hosts only; splunk absent on standard Fedora
  if $CSB_HOST && _splunk_entry=$(getent passwd splunk 2>/dev/null) && [[ -n "$_splunk_entry" ]]; then
    _splunk_shell=$(echo "$_splunk_entry" | cut -d: -f7)
    if [[ "$_splunk_shell" =~ ^(/sbin/nologin|/usr/sbin/nologin|/usr/bin/nologin|/bin/false)$ ]]; then record "splunk-shell" "PASS"
    else record "splunk-shell" "FAIL" "splunk shell='$_splunk_shell', expected a nologin shell (CIS 5.6)"; fi
    unset _splunk_shell _splunk_entry
  fi

  # Login banner deployed to /etc/issue (CIS 1.7.1)
  # Skipped on RHEL CSB only — IT deploys a mandated corporate legal banner there; the playbook
  # guard is `not csb_rhel` (roles/system/tasks/main.yml), so hybrid Fedora CSB gets the banner.
  if grep -qi 'authorized users' /etc/issue 2>/dev/null; then record "login-banner" "PASS"
  elif $_csb_non_fedora; then record "login-banner" "WARN" "skipped on RHEL CSB — IT deploys mandated legal banner; Ansible does not write /etc/issue"
  else record "login-banner" "FAIL" "login banner not deployed or missing expected text (/etc/issue)"; fi

  # Critical file permissions (CIS 6.1.x)
  shadow_mode=$(stat -c '%a' /etc/shadow 2>/dev/null || echo "?")
  if [[ "$shadow_mode" == "0" ]]; then record "shadow-perms" "PASS"
  elif grep -qiE '^ID=debian' /etc/os-release 2>/dev/null && [[ "$shadow_mode" == "640" ]]; then record "shadow-perms" "PASS"
  else record "shadow-perms" "FAIL" "permissions $shadow_mode, expected 0000 (Fedora/RHEL) or 0640 (Debian)"; fi
  gshadow_mode=$(stat -c '%a' /etc/gshadow 2>/dev/null || echo "?")
  if [[ "$gshadow_mode" == "0" ]]; then record "gshadow-perms" "PASS"
  elif grep -qiE '^ID=debian' /etc/os-release 2>/dev/null && [[ "$gshadow_mode" == "640" ]]; then record "gshadow-perms" "PASS"
  else record "gshadow-perms" "FAIL" "permissions $gshadow_mode, expected 0000 (Fedora/RHEL) or 0640 (Debian)"; fi

  # TMOUT session timeout (CIS 5.5.5) — verify numeric value <=900s in bash (profile.d) and zsh (/etc/zshrc)
  # Debian has no profile.d/tmout.sh (see session_timeout.yml); bash TMOUT lives in /etc/bash.bashrc
  _bash_tmout_file="/etc/profile.d/tmout.sh"
  grep -qiE '^ID=debian' /etc/os-release 2>/dev/null && _bash_tmout_file="/etc/bash.bashrc"
  _tmout_val=$(grep -oP '^(readonly\s+)?TMOUT=\K[0-9]+' "$_bash_tmout_file" 2>/dev/null || echo "")
  if [[ -n "$_tmout_val" && "$_tmout_val" -gt 0 && "$_tmout_val" -le 900 ]]; then
    record "tmout-bash" "PASS"
  elif [[ -z "$_tmout_val" ]]; then
    record "tmout-bash" "WARN" "$_bash_tmout_file missing or TMOUT not set — may be intentional (system_tmout: 0 disables)"
  else
    record "tmout-bash" "FAIL" "TMOUT=$_tmout_val exceeds CIS 5.5.5 maximum of 900s"
  fi
  # Debian's zsh binary reads /etc/zsh/zshrc, not /etc/zshrc (which is silently ignored there)
  _zsh_tmout_file="/etc/zshrc"
  grep -qiE '^ID=debian' /etc/os-release 2>/dev/null && _zsh_tmout_file="/etc/zsh/zshrc"
  _tmout_zsh=$(grep -oP '^(typeset -xr\s+|readonly\s+)?TMOUT=\K[0-9]+' "$_zsh_tmout_file" 2>/dev/null || echo "")
  if [[ -n "$_tmout_zsh" && "$_tmout_zsh" -gt 0 && "$_tmout_zsh" -le 900 ]]; then
    record "tmout-zsh" "PASS"
  elif [[ -z "$_tmout_zsh" ]]; then
    record "tmout-zsh" "WARN" "$_zsh_tmout_file missing TMOUT — may be intentional (system_tmout: 0 disables)"
  else
    record "tmout-zsh" "FAIL" "TMOUT=$_tmout_zsh in $_zsh_tmout_file exceeds CIS 5.5.5 maximum of 900s"
  fi
  unset _zsh_tmout_file _bash_tmout_file _tmout_val _tmout_zsh

  # /tmp hardening (CIS 1.1.2.x) — noexec/nosuid/nodev all required
  _tmp_opts=$(findmnt -n -o OPTIONS /tmp 2>/dev/null || echo "")
  _tmp_dropin="/etc/systemd/system/tmp.mount.d/hardening.conf"
  if [[ "$_tmp_opts" != *nosuid* ]] || [[ "$_tmp_opts" != *nodev* ]]; then
    record "tmp-hardening" "FAIL" "/tmp missing nosuid/nodev: $_tmp_opts"
  elif [[ "$_tmp_opts" == *noexec* ]]; then
    record "tmp-hardening" "PASS"
  elif [[ ! -f "$_tmp_dropin" ]]; then
    record "tmp-hardening" "WARN" "tmp.mount.d/hardening.conf missing — system role may not have run"
  elif grep -q noexec "$_tmp_dropin" 2>/dev/null; then
    record "tmp-hardening" "FAIL" "/tmp noexec in drop-in but not mounted: $_tmp_opts"
  else
    record "tmp-hardening" "PASS" "noexec off (system_tmp_noexec false or RHEL CSB; nosuid/nodev enforced)"
  fi
  unset _tmp_opts _tmp_dropin

  # /dev/shm hardening (CIS 1.1.7.x) — noexec (unless system_devshm_noexec: false)/nosuid/nodev required
  _shm_opts=$(findmnt -n -o OPTIONS /dev/shm 2>/dev/null || echo "")
  if { [[ "$_shm_opts" == *noexec* ]] || ! $_devshm_noexec; } && [[ "$_shm_opts" == *nosuid* ]] && [[ "$_shm_opts" == *nodev* ]]; then
    record "shm-hardening" "PASS"
  else record "shm-hardening" "FAIL" "/dev/shm missing hardening options: $_shm_opts"; fi
  unset _shm_opts
  # On RHEL CSB, fstab is IT-managed so Ansible deploys dev-shm-harden.service to re-apply
  # hardening on each boot. Verify the service is enabled — if it isn't, a reboot loses
  # nosuid/nodev/noexec and the shm-hardening check above would pass until next reboot.
  if $_csb_non_fedora; then  # unit is deployed only when csb_rhel
    if systemctl is-enabled dev-shm-harden.service &>/dev/null; then record "dev-shm-harden-enabled" "PASS"
    else record "dev-shm-harden-enabled" "FAIL" "dev-shm-harden.service not enabled on CSB — /dev/shm hardening lost on reboot"; fi
  fi

  # /home nosuid (CIS 1.1.9) — nosuid prevents setuid binaries copied into $HOME from gaining elevated privileges
  # Skipped on CSB — IT manages /home mount (may be NFS/autofs for LDAP users; remounting with nosuid may break access)
  if findmnt -n /home &>/dev/null; then
    _home_opts=$(findmnt -n -o OPTIONS /home 2>/dev/null || echo "")
    if [[ "$_home_opts" == *nosuid* ]] && [[ "$_home_opts" == *nodev* ]]; then record "home-nosuid" "PASS"
    elif $_csb_non_fedora; then record "home-nosuid" "WARN" "skipped on RHEL CSB — IT manages /home mount (may be NFS/autofs); nosuid not applied"
    else record "home-nosuid" "FAIL" "/home is a separate mount but nosuid/nodev not set: $_home_opts"; fi
    unset _home_opts
  else record "home-nosuid" "WARN" "/home is on the root filesystem — nosuid not verifiable without a separate /home mount"; fi

  # /boot hardening — nosuid,nodev,noexec (guard: /boot may not be a separate mountpoint)
  if findmnt -n /boot &>/dev/null; then
    _boot_opts=$(findmnt -n -o OPTIONS /boot 2>/dev/null || echo "")
    if [[ "$_boot_opts" == *nosuid* ]] && [[ "$_boot_opts" == *nodev* ]] && [[ "$_boot_opts" == *noexec* ]]; then
      record "boot-hardening" "PASS"
    elif $_csb_non_fedora; then record "boot-hardening" "WARN" "/boot missing hardening options on RHEL CSB (IT manages fstab; boot-harden.service re-applies on reboot): $_boot_opts"
    else record "boot-hardening" "FAIL" "/boot missing hardening options: $_boot_opts"; fi
    unset _boot_opts
    # On RHEL CSB, fstab is IT-managed so Ansible deploys boot-harden.service to re-apply
    # hardening on each boot. Verify the service is enabled — if it isn't, a reboot loses
    # nosuid/nodev/noexec and the boot-hardening check above would pass until next reboot.
    if $_csb_non_fedora; then  # unit is deployed only when csb_rhel
      if systemctl is-enabled boot-harden.service &>/dev/null; then record "boot-harden-enabled" "PASS"
      else record "boot-harden-enabled" "FAIL" "boot-harden.service not enabled on CSB — /boot hardening lost on reboot"; fi
    fi
  fi

  # /boot/efi hardening — nosuid,noexec (vfat does not support nodev)
  if findmnt -n /boot/efi &>/dev/null; then
    _efi_opts=$(findmnt -n -o OPTIONS /boot/efi 2>/dev/null || echo "")
    if [[ "$_efi_opts" == *nosuid* ]] && [[ "$_efi_opts" == *noexec* ]]; then
      record "boot-efi-hardening" "PASS"
    elif $_csb_non_fedora; then
      record "boot-efi-hardening" "WARN" "/boot/efi missing nosuid/noexec on RHEL CSB: $_efi_opts (IT manages fstab; boot-efi-harden.service re-applies on reboot)"
    else
      record "boot-efi-hardening" "FAIL" "/boot/efi missing nosuid/noexec: $_efi_opts"
    fi
    unset _efi_opts
    # On CSB, Ansible deploys boot-efi-harden.service to re-apply options each boot.
    # Verify it is enabled — silent enable failure (ignore_errors: true) leaves no other signal.
    if $_csb_non_fedora; then  # unit is deployed only when csb_rhel
      if systemctl is-enabled boot-efi-harden.service &>/dev/null; then
        record "boot-efi-harden-enabled" "PASS"
      else
        record "boot-efi-harden-enabled" "FAIL" "boot-efi-harden.service not enabled on CSB — /boot/efi hardening lost on reboot"
      fi
    fi
  fi

  # kernel.core_pattern safety — must begin with | (pipe to handler), never a raw path
  _core_pattern="$(_sysctl -n kernel.core_pattern 2>/dev/null || echo '?')"
  if [[ "$_core_pattern" == "|"* ]]; then record "core-pattern" "PASS"
  else record "core-pattern" "FAIL" "kernel.core_pattern='$_core_pattern' does not start with | (pipe handler required; raw core files expose data)"; fi

  # inotify limits (required for IDE/file-watcher tools — system role sets these)
  _inotify_watches=$(_sysctl -n fs.inotify.max_user_watches 2>/dev/null || echo "0")
  if [[ "$_inotify_watches" -ge 1048576 ]] 2>/dev/null; then record "inotify-max-user-watches" "PASS"
  else record "inotify-max-user-watches" "FAIL" "fs.inotify.max_user_watches=$_inotify_watches, expected >=1048576 (run: make apply CHUNK=sys_sysctl)"; fi
  unset _inotify_watches
  _inotify_instances=$(_sysctl -n fs.inotify.max_user_instances 2>/dev/null || echo "0")
  if [[ "$_inotify_instances" -ge 8192 ]] 2>/dev/null; then record "inotify-max-user-instances" "PASS"
  else record "inotify-max-user-instances" "FAIL" "fs.inotify.max_user_instances=$_inotify_instances, expected >=8192 (run: make apply CHUNK=sys_sysctl)"; fi
  unset _inotify_instances

  # ctrl+alt+del disabled (physical security)
  if [[ "$(systemctl is-enabled ctrl-alt-del.target 2>/dev/null)" == "masked" ]]; then record "ctrl-alt-del-masked" "PASS"
  else record "ctrl-alt-del-masked" "FAIL" "ctrl-alt-del.target not masked"; fi

  # dnf-automatic (dnf hosts only; the role does not install it on Debian)
  timer="dnf-automatic.timer"
  command -v dnf5 &>/dev/null && timer="dnf5-automatic.timer"
  if systemctl is-enabled "$timer" &>/dev/null && systemctl is-active "$timer" &>/dev/null; then
    record "dnf-automatic" "PASS"
  elif systemctl is-enabled "$timer" &>/dev/null; then
    record "dnf-automatic" "WARN" "timer enabled but not active (reboot or: systemctl start $timer)"
  elif ! command -v rpm &>/dev/null; then
    record "dnf-automatic" "SKIP" "dnf-automatic is installed on dnf hosts only"
  elif ${_csb_non_fedora:-false}; then
    record "dnf-automatic" "PASS" "not applied on RHEL CSB — IT manages updates (dnf_automatic.yml not run when csb_rhel)"
  else record "dnf-automatic" "WARN" "timer not enabled"; fi
  # Flatpak update timer (dnf_automatic.yml; only where flatpak is installed, not on RHEL CSB)
  if [[ -x /usr/bin/flatpak ]] && ! ${_csb_non_fedora:-false}; then
    if systemctl is-failed --quiet flatpak-update.service; then
      record "flatpak-update" "FAIL" "last run failed: journalctl -u flatpak-update"
    elif systemctl is-enabled flatpak-update.timer &>/dev/null; then record "flatpak-update" "PASS"
    else record "flatpak-update" "WARN" "flatpak-update.timer not enabled (make apply CHUNK=sys_time_dns)"; fi
  fi

  # RPM Fusion free repo (Fedora only; mirrors repos_dnf not csb_rhel guard)
  if ! $_rpmfusion_free; then
    record "rpmfusion-free-repo" "SKIP" "repo_rpmfusion_free: false in config.yml"
  elif grep -qiE '^ID=fedora' /etc/os-release 2>/dev/null; then
    # Read repo files only: `dnf repolist` would refresh metadata over the network
    if cat /etc/yum.repos.d/*.repo 2>/dev/null | awk '/^\[/{in_r=($0=="[rpmfusion-free]")} in_r&&/^enabled[[:space:]]*=[[:space:]]*1/{ok=1} END{exit !ok}'; then record "rpmfusion-free-repo" "PASS"
    else record "rpmfusion-free-repo" "WARN" "rpmfusion-free repo not enabled (run: make repos_dnf; default repo_rpmfusion_free=true)"; fi
  fi

  # TLP is an explicit opt-in; native power management is the baseline.
  if $_tlp_enabled; then
    # TLP power management (ThinkPad battery care)
    if systemctl is-enabled tlp.service &>/dev/null && systemctl is-active tlp.service &>/dev/null; then
      record "tlp-service" "PASS"
    elif systemctl is-enabled tlp.service &>/dev/null; then
      record "tlp-service" "WARN" "enabled but not active (reboot or: systemctl start tlp.service)"
    elif grep -qiE '^ID=debian' /etc/os-release 2>/dev/null && [[ -d /sys/class/power_supply/BAT0 ]]; then
      record "tlp-service" "WARN" "TLP not installed on Debian (apt package not managed by this role) — battery charge thresholds absent on laptop hardware"
    elif $CSB_HOST && $_is_rhel && [[ -d /sys/class/power_supply/BAT0 ]]; then
      record "tlp-service" "WARN" "TLP intentionally absent on RHEL CSB (IT manages power policy)"
    elif [[ -d /sys/class/power_supply/BAT0 ]]; then
      record "tlp-service" "FAIL" "tlp.service not enabled on laptop hardware (battery threshold protection absent)"
    else record "tlp-service" "WARN" "tlp.service not enabled"; fi
    if [[ -d /sys/class/power_supply/BAT0 ]]; then
      if [[ -f /etc/tlp.d/50-thinkpad.conf ]]; then record "tlp-config" "PASS"
      else record "tlp-config" "WARN" "ThinkPad TLP config not deployed (/etc/tlp.d/50-thinkpad.conf)"; fi
    fi
    # Battery charge threshold (ThinkPad sysfs — only present on supported hardware)
    if [[ -f /sys/class/power_supply/BAT0/charge_control_end_threshold ]]; then
      _bat_end=$(cat "/sys/class/power_supply/BAT0/charge_control_end_threshold" 2>/dev/null || echo "?")
      if [[ "$_bat_end" != "?" && "$_bat_end" -lt 100 ]] 2>/dev/null; then record "tlp-bat-threshold" "PASS"
      else record "tlp-bat-threshold" "WARN" "end threshold=$_bat_end (expected <100 for battery longevity)"; fi
      unset _bat_end
    fi
    if [[ -f /sys/class/power_supply/BAT0/charge_control_start_threshold ]]; then
      _bat_start=$(cat "/sys/class/power_supply/BAT0/charge_control_start_threshold" 2>/dev/null || echo "?")
      if [[ "$_bat_start" != "?" && "$_bat_start" -gt 0 && "$_bat_start" -lt 100 ]] 2>/dev/null; then
        record "tlp-bat-start-threshold" "PASS"
      else record "tlp-bat-start-threshold" "WARN" "start threshold=$_bat_start (expected >0 and <100)"; fi
      unset _bat_start
    fi
    if command -v tlp &>/dev/null || [[ -f /etc/tlp.d/50-thinkpad.conf ]]; then
      if [[ "$(systemctl is-enabled power-profiles-daemon 2>/dev/null)" == "masked" ]]; then record "ppd-masked" "PASS"
      else record "ppd-masked" "FAIL" "power-profiles-daemon not masked — conflicts with TLP over battery thresholds and ACPI platform profiles"; fi
      if [[ "$(systemctl is-enabled tuned 2>/dev/null)" == "masked" ]]; then record "tuned-masked" "PASS"
      else record "tuned-masked" "FAIL" "tuned not masked while TLP is configured"; fi
      if [[ "$(systemctl is-enabled tuned-ppd 2>/dev/null)" == "masked" ]]; then record "tuned-ppd-masked" "PASS"
      else record "tuned-ppd-masked" "FAIL" "tuned-ppd not masked — conflicts with TLP on Fedora 44"; fi
    fi
  else
    record "tlp-service" "SKIP" "native power baseline (system_tlp_enabled=false)"
  fi

  # dconf system policies (CIS 1.8.3-1.8.8) — only relevant on GNOME systems
  if ! systemctl cat gdm.service &>/dev/null; then
    record "dconf-policies" "PASS" "GDM not installed — dconf system policies are GNOME-specific (Sway/i3 systems not affected)"
  elif $_csb_non_fedora; then
    record "dconf-policies" "WARN" "dconf hardening skipped on CSB — IT manages GDM banner and screensaver policy (Satellite/SCAP)"
  else
  # Source key files checked directly — no D-Bus session required for smoke tests.
  # Compiled databases are produced by 'dconf update'; absence means it never ran.
  if [[ -f /etc/dconf/db/local ]]; then record "dconf-db-local" "PASS"
  else record "dconf-db-local" "FAIL" "compiled database /etc/dconf/db/local missing (run: dconf update)"; fi
  # GDM database — WARN not FAIL: not every session uses GDM
  if [[ -f /etc/dconf/db/gdm ]]; then record "dconf-db-gdm" "PASS"
  else record "dconf-db-gdm" "WARN" "/etc/dconf/db/gdm missing although gdm.service exists — run: make apply CHUNK=sys_baseline"; fi
  # Media-handling automount/autorun (CIS 1.8.6-1.8.8)
  if grep -q '^automount=false' /etc/dconf/db/local.d/50-hardening 2>/dev/null && \
     grep -q '^autorun-never=true' /etc/dconf/db/local.d/50-hardening 2>/dev/null && \
     grep -q '^automount-open=false' /etc/dconf/db/local.d/50-hardening 2>/dev/null; then
    record "dconf-media-handling" "PASS"
  elif [[ -f /etc/dconf/db/local.d/50-hardening ]]; then
    record "dconf-media-handling" "FAIL" "automount=false or autorun-never=true or automount-open=false missing in /etc/dconf/db/local.d/50-hardening"
  else record "dconf-media-handling" "FAIL" "/etc/dconf/db/local.d/50-hardening not deployed"; fi
  # Media-handling policy locks (CIS 1.8.6-1.8.8)
  if grep -q '^/org/gnome/desktop/media-handling/automount$' /etc/dconf/db/local.d/locks/50-hardening 2>/dev/null && \
     grep -q '^/org/gnome/desktop/media-handling/autorun-never$' /etc/dconf/db/local.d/locks/50-hardening 2>/dev/null && \
     grep -q '^/org/gnome/desktop/media-handling/automount-open$' /etc/dconf/db/local.d/locks/50-hardening 2>/dev/null; then
    record "dconf-media-locks" "PASS"
  else record "dconf-media-locks" "FAIL" "media-handling keys not locked in /etc/dconf/db/local.d/locks/50-hardening"; fi
  # IT owns idle-delay/lock policy on CSB hosts; no screensaver checks there
  if ! $CSB_HOST; then
    # Screensaver idle-delay + lock-enabled (CIS 1.8.4/1.8.5)
    if grep -q '^lock-enabled=true' /etc/dconf/db/local.d/51-screensaver 2>/dev/null && \
       grep -q '^idle-delay=uint32 [0-9]\+' /etc/dconf/db/local.d/51-screensaver 2>/dev/null; then
      record "dconf-screensaver" "PASS"
    elif [[ -f /etc/dconf/db/local.d/51-screensaver ]]; then
      record "dconf-screensaver" "FAIL" "lock-enabled=true or idle-delay=uint32 N missing in /etc/dconf/db/local.d/51-screensaver"
    else record "dconf-screensaver" "FAIL" "/etc/dconf/db/local.d/51-screensaver not deployed"; fi
    # Screensaver policy locks (CIS 1.8.5)
    if grep -q '^/org/gnome/desktop/screensaver/lock-enabled$' /etc/dconf/db/local.d/locks/51-screensaver 2>/dev/null && \
       grep -q '^/org/gnome/desktop/session/idle-delay$' /etc/dconf/db/local.d/locks/51-screensaver 2>/dev/null && \
       grep -q '^/org/gnome/desktop/screensaver/lock-delay$' /etc/dconf/db/local.d/locks/51-screensaver 2>/dev/null; then
      record "dconf-screensaver-locks" "PASS"
    else record "dconf-screensaver-locks" "FAIL" "screensaver/idle/lock-delay keys not locked in /etc/dconf/db/local.d/locks/51-screensaver"; fi
  fi
  # GDM login screen: hide user list (CIS 1.8.3) — WARN not FAIL: not every session uses GDM
  if grep -q '^disable-user-list=true' /etc/dconf/db/gdm.d/03-hardening 2>/dev/null; then
    record "dconf-gdm-user-list" "PASS"
  elif [[ ! -f /etc/dconf/db/gdm.d/03-hardening ]]; then
    record "dconf-gdm-user-list" "WARN" "gdm.d/03-hardening not deployed although gdm.service exists — run: make apply CHUNK=sys_baseline"
  else record "dconf-gdm-user-list" "FAIL" "disable-user-list=true missing in /etc/dconf/db/gdm.d/03-hardening"; fi
  # GDM lock file: ensure disable-user-list cannot be overridden by users
  if grep -q '^/org/gnome/login-screen/disable-user-list$' /etc/dconf/db/gdm.d/locks/03-hardening 2>/dev/null; then
    record "dconf-gdm-user-list-lock" "PASS"
  elif [[ ! -f /etc/dconf/db/gdm.d/03-hardening ]]; then
    record "dconf-gdm-user-list-lock" "WARN" "gdm.d/locks/03-hardening not checked (gdm.d/03-hardening missing)"
  else record "dconf-gdm-user-list-lock" "FAIL" "disable-user-list not locked in /etc/dconf/db/gdm.d/locks/03-hardening"; fi
  # XDMCP disabled (CIS 1.8.10) — prevents remote graphical session requests on UDP/TCP 177
  if [[ ! -f /etc/gdm/custom.conf ]]; then
    record "gdm-xdmcp-disabled" "FAIL" "/etc/gdm/custom.conf absent — XDMCP (CIS 1.8.10) not configured; UDP/TCP 177 may be enabled"
  elif awk '/^\[xdmcp\]/{f=1} /^\[/ && !/^\[xdmcp\]/{f=0} f && /^[Ee]nable[[:space:]]*=[[:space:]]*false/{found=1} END{exit !found}' /etc/gdm/custom.conf 2>/dev/null; then
    record "gdm-xdmcp-disabled" "PASS"
  else
    record "gdm-xdmcp-disabled" "FAIL" "Enable=false missing from [xdmcp] section in /etc/gdm/custom.conf (CIS 1.8.10)"
  fi
  fi  # end GDM check

  # Unexpected listening ports (non-loopback)
  if ! command -v ss &>/dev/null; then record "no-open-ports" "WARN" "ss not installed — cannot check for unexpected listeners"
  else
    listeners=$(ss -tulnp 2>/dev/null | awk '$5 !~ /^(127\.|\[::1\]:)/' | grep -vE ":(22|${_ssh_port:-$_cfg_ssh_port})([^0-9]|$)" | tail -n +2 || true)
    if [[ -z "$listeners" ]]; then record "no-open-ports" "PASS"
    else record "no-open-ports" "WARN" "$listeners"; fi
  fi

  _system_umask="${_system_umask:-027}"
  # Validate: system_umask must contain only octal digits (0-7) to prevent regex injection in grep -F
  if ! [[ "$_system_umask" =~ ^[0-7]+$ ]]; then
    record "system-umask-validation" "FAIL" "system_umask='$_system_umask' contains invalid characters (must be octal digits 0-7)"
    _system_umask="027"
  fi

  _system_keymap="${_system_keymap:-us}"
  # Validate: system_keymap must contain only alphanumeric characters, hyphens, and underscores
  if ! [[ "$_system_keymap" =~ ^[a-zA-Z0-9_-]+$ ]]; then
    record "system-keymap-validation" "FAIL" "system_keymap='$_system_keymap' contains invalid characters (alphanumeric/hyphen/underscore only)"
    _system_keymap="us"
  fi

  # login.defs password aging (CIS 5.4.x)
  # Skipped on RHEL CSB only (role guard: not csb_rhel) — IPA/SSSD + IT group policy governs local
  # accounts there. Hybrid Fedora CSB applies login.defs and chage for local accounts.
  _pass_max_days=$(awk '/^PASS_MAX_DAYS[[:space:]]/{print $2}' /etc/login.defs 2>/dev/null || echo "")
  if [[ -n "$_pass_max_days" && "$_pass_max_days" -ge 1 && "$_pass_max_days" -le 365 ]]; then record "pass-max-days" "PASS"
  elif $_csb_non_fedora; then record "pass-max-days" "WARN" "skipped on RHEL CSB — login.defs not modified; IT group policy governs password aging"
  else record "pass-max-days" "FAIL" "PASS_MAX_DAYS=${_pass_max_days:-unset} not in CIS range 1-365 in login.defs"; fi
  if grep -qE "^UMASK[[:space:]]+${_system_umask}([[:space:]]+#.*)?$" /etc/login.defs 2>/dev/null; then record "umask-login-defs" "PASS"
  elif $_csb_non_fedora; then record "umask-login-defs" "WARN" "skipped on RHEL CSB — login.defs not modified"
  else record "umask-login-defs" "FAIL" "UMASK not set to ${_system_umask} in login.defs"; fi
  _inactive_useradd=$(awk -F= '/^INACTIVE=/{print $2}' /etc/default/useradd 2>/dev/null || echo "")
  if [[ -n "$_inactive_useradd" && "$_inactive_useradd" -ge 1 && "$_inactive_useradd" -le 30 ]]; then record "inactive-lock" "PASS"
  elif $_csb_non_fedora; then record "inactive-lock" "WARN" "skipped on RHEL CSB — INACTIVE not set (would lock IT-managed service accounts with non-rotating passwords)"
  else record "inactive-lock" "FAIL" "INACTIVE=${_inactive_useradd:-unset} not in CIS range 1-30 in /etc/default/useradd"; fi
  # CIS 5.5.1.5: verify chage -I 30 was applied to the existing user account (not just new-account default).
  # useradd INACTIVE=30 only governs future accounts created with useradd — the retroactive chage
  # updates /etc/shadow field 7 directly for the pre-existing user. Requires root to read /etc/shadow.
  if [[ "$EUID" -eq 0 ]]; then
    _chage_user="${SUDO_USER:-$USER}"
    [[ "$_chage_user" != "root" ]] || _chage_user=""  # direct root login: the provisioned account is unknown
    _shadow_line=$(awk -F: -v u="$_chage_user" '$1==u' /etc/shadow 2>/dev/null)
    if [[ -z "$_chage_user" ]]; then
      record "chage-inactive-user" "WARN" "skipped — running as root without sudo; re-run via sudo from the provisioned account"
    elif [[ -z "$_shadow_line" ]]; then
      record "chage-inactive-user" "WARN" "no shadow entry for '$_chage_user' (SSSD/IPA domain account?)"
    else
      _inactive_val=$(awk -F: '{print $7}' <<< "$_shadow_line")
      if [[ -n "$_inactive_val" && "$_inactive_val" -ge 1 && "$_inactive_val" -le 30 ]]; then record "chage-inactive-user" "PASS"
      elif $_csb_non_fedora; then record "chage-inactive-user" "WARN" "skipped on RHEL CSB — Ansible intentionally omits chage -I 30 (IPA krbPwdPolicy manages inactive lockout centrally)"
      else record "chage-inactive-user" "FAIL" "shadow INACTIVE='$_inactive_val' for '$_chage_user', not in CIS range 1-30 (CIS 5.5.1.5 — run: chage -I 30 $_chage_user)"; fi
    fi
    unset _chage_user _inactive_val _shadow_line
  else record "chage-inactive-user" "WARN" "skipped — reading /etc/shadow requires root (re-run with sudo for full check)"; fi
  _pass_min_days=$(awk '/^PASS_MIN_DAYS[[:space:]]/{print $2}' /etc/login.defs 2>/dev/null || echo "")
  if [[ -n "$_pass_min_days" && "$_pass_min_days" -ge 1 ]]; then record "pass-min-days" "PASS"
  elif $_csb_non_fedora; then record "pass-min-days" "WARN" "skipped on RHEL CSB — login.defs not modified; IT group policy governs password aging"
  else record "pass-min-days" "FAIL" "PASS_MIN_DAYS=${_pass_min_days:-unset} not >= 1 in login.defs (CIS minimum)"; fi
  _pass_warn_age=$(awk '/^PASS_WARN_AGE[[:space:]]/{print $2}' /etc/login.defs 2>/dev/null || echo "")
  if [[ -n "$_pass_warn_age" && "$_pass_warn_age" -ge 7 ]]; then record "pass-warn-age" "PASS"
  elif $_csb_non_fedora; then record "pass-warn-age" "WARN" "skipped on RHEL CSB — login.defs not modified; IT group policy governs password aging"
  else record "pass-warn-age" "FAIL" "PASS_WARN_AGE=${_pass_warn_age:-unset} not >= 7 in login.defs (CIS minimum)"; fi
  if grep -qE '^HOME_MODE[[:space:]]+0?[0-7][0145]0[[:space:]]*(#.*)?$' /etc/login.defs 2>/dev/null; then record "home-mode" "PASS"
  elif $_csb_non_fedora; then record "home-mode" "WARN" "skipped on RHEL CSB — login.defs not modified"
  else record "home-mode" "FAIL" "HOME_MODE missing or allows group write/other access in login.defs (CIS)"; fi

  # Console keymap
  if grep -q "^KEYMAP=${_system_keymap}$" /etc/vconsole.conf 2>/dev/null; then record "vconsole-keymap" "PASS"
  else record "vconsole-keymap" "FAIL" "KEYMAP=${_system_keymap} not set in /etc/vconsole.conf"; fi

  # logind IdleAction=lock (physical security)
  if grep -q '^IdleAction=lock' /etc/systemd/logind.conf.d/99-hardening.conf 2>/dev/null; then
    record "logind-idle-lock" "PASS"
  elif $_csb_non_fedora; then record "logind-idle-lock" "WARN" "skipped on RHEL CSB — IT manages session policy"
  else record "logind-idle-lock" "FAIL" "logind IdleAction not set to lock — check /etc/systemd/logind.conf.d/99-hardening.conf; fix: make apply CHUNK=sys_baseline"; fi
  if grep -qE '^IdleActionSec=[1-9]' /etc/systemd/logind.conf.d/99-hardening.conf 2>/dev/null; then
    record "logind-idle-sec" "PASS"
  elif $_csb_non_fedora; then record "logind-idle-sec" "WARN" "skipped on RHEL CSB — IT manages session policy"
  else record "logind-idle-sec" "FAIL" "logind IdleActionSec not configured (idle-lock timeout undefined) — check /etc/systemd/logind.conf.d/99-hardening.conf; fix: make apply CHUNK=sys_baseline"; fi

  # Session lingering (required for rootless podman.socket to survive provisioning SSH sessions)
  if [[ "${SUDO_USER:-$USER}" == "root" ]]; then
    record "session-linger" "WARN" "skipped — running as root without sudo; re-run via sudo or as the provisioned user"
  elif loginctl show-user "${SUDO_USER:-$USER}" --property=Linger 2>/dev/null | grep -q "^Linger=yes"; then
    record "session-linger" "PASS"
  else record "session-linger" "FAIL" "linger not enabled — podman.socket dies when provisioning SSH session ends"; fi
  # Podman user socket (required for 'kind create cluster' via DOCKER_HOST — 'make kind' in OVN-K/Submariner)
  if [[ -S "${XDG_RUNTIME_DIR:-/run/user/${SUDO_UID:-$(id -u)}}/podman/podman.sock" ]]; then
    record "podman-socket" "PASS"
  else record "podman-socket" "WARN" "Podman user socket not present — kind create cluster will fail (re-login or restart podman.socket)"; fi
  # Verify podman user socket is durably enabled (survives reboot); complements the runtime -S check above.
  if $SYSTEM_ONLY; then
    record "podman-socket-enabled" "SKIP" "verified in the real user session"
  elif [[ "$EUID" -eq 0 && -n "${SUDO_USER:-}" ]]; then
    record "podman-socket-enabled" "SKIP" "user-scope systemd is unreachable under sudo; re-run: make smoke-test-user"
  elif systemctl --user is-enabled podman.socket &>/dev/null; then
    record "podman-socket-enabled" "PASS"
  else record "podman-socket-enabled" "FAIL" "podman.socket not enabled — socket will not start on reboot; fix: systemctl --user enable podman.socket"; fi

  _sysctl_check "kernel.kptr_restrict"               "2" "sysctl-kptr-restrict"
  # kexec: read expected value from deployed config (system_kexec_load_disabled defaults to 1 in roles/system/defaults)
  _kexec_expected=$(awk -F' *= *' '/^kernel\.kexec_load_disabled/{print $2}' /etc/sysctl.d/90-hardening.conf 2>/dev/null || true)
  _sysctl_check "kernel.kexec_load_disabled" "${_kexec_expected:-1}" "sysctl-kexec-disabled"
  _io_uring_expected=$(awk -F' *= *' '/^kernel\.io_uring_disabled/{print $2}' /etc/sysctl.d/90-hardening.conf 2>/dev/null || true)
  _sysctl_check "kernel.io_uring_disabled" "${_io_uring_expected:-1}" "sysctl-io-uring-disabled"
  _sysctl_check "kernel.dmesg_restrict"              "1" "sysctl-dmesg-restrict"
  # unprivileged_bpf: 1=disabled(write-once), 2=disabled(resettable). Both are valid.
  _bpf_disabled=$(_sysctl -n kernel.unprivileged_bpf_disabled 2>/dev/null) || true
  if [[ -n "$_bpf_disabled" && "$_bpf_disabled" -ge 1 ]]; then record "sysctl-bpf-restrict" "PASS"
  elif [[ -z "$_bpf_disabled" && "$EUID" -ne 0 ]]; then record "sysctl-bpf-restrict" "WARN" "unreadable as non-root"
  else record "sysctl-bpf-restrict" "FAIL" "kernel.unprivileged_bpf_disabled=$_bpf_disabled expected >=1"; fi
  _perf_expected=$(awk -F' *= *' '/^kernel\.perf_event_paranoid/{print $2}' /etc/sysctl.d/90-hardening.conf 2>/dev/null || true)
  _sysctl_check "kernel.perf_event_paranoid" "${_perf_expected:-1}" "sysctl-perf-paranoid"
  # bpf_jit_harden: read expected from deployed config (system_bpf_jit_harden in config.yml may override default 1).
  # Default is 1 (constant blinding for unprivileged callers only); 2=blind all callers including root.
  _bpf_jit_harden_expected=$(awk -F' *= *' '/^net\.core\.bpf_jit_harden/{print $2}' /etc/sysctl.d/90-hardening.conf 2>/dev/null || true)
  _sysctl_check "net.core.bpf_jit_harden" "${_bpf_jit_harden_expected:-1}" "sysctl-bpf-jit-harden"
  _sysctl_check "kernel.randomize_va_space"          "2" "sysctl-aslr"
  _sysctl_check "fs.suid_dumpable"                   "0" "sysctl-suid-dumpable"
  _sysctl_check "net.ipv4.tcp_syncookies"            "1" "sysctl-syncookies"
  # tcp_timestamps: CIS 3.3.9 recommends 0; playbook default is 1 for OVN-K/Submariner RTTM/PAWS on high-BDP links.
  # Override via system_sysctl_extra: {net.ipv4.tcp_timestamps: 0} in config.yml to comply with CIS.
  _ts_expected=$(awk -F' *= *' '/^net\.ipv4\.tcp_timestamps/{print $2}' /etc/sysctl.d/90-hardening.conf 2>/dev/null || true)
  _sysctl_check "net.ipv4.tcp_timestamps" "${_ts_expected:-1}" "sysctl-tcp-timestamps"
  if [[ "${_ts_expected:-1}" != "0" ]]; then
    record "sysctl-tcp-timestamps-cis" "WARN" "net.ipv4.tcp_timestamps=${_ts_expected:-1} deviates from CIS 3.3.9 (recommended 0); override via system_sysctl_extra: {net.ipv4.tcp_timestamps: 0} in config.yml"
  fi
  _sysctl_check "net.ipv4.conf.all.accept_redirects"        "0" "sysctl-no-accept-redirects"
  _sysctl_check "net.ipv4.conf.default.accept_redirects"    "0" "sysctl-no-accept-redirects-default"
  _sysctl_check "net.ipv6.conf.all.accept_redirects"        "0" "sysctl-no-accept-redirects-v6"
  _sysctl_check "net.ipv6.conf.default.accept_redirects"    "0" "sysctl-no-accept-redirects-v6-default"
  _sysctl_check "net.ipv4.conf.all.send_redirects"          "0" "sysctl-no-send-redirects"
  _sysctl_check "net.ipv4.conf.default.send_redirects"      "0" "sysctl-no-send-redirects-default"
  _sysctl_check "net.ipv4.conf.all.accept_source_route"     "0" "sysctl-no-source-route"
  _sysctl_check "net.ipv4.conf.default.accept_source_route" "0" "sysctl-no-source-route-default"
  _sysctl_check "net.ipv6.conf.all.accept_source_route"     "0" "sysctl-no-source-route-v6"
  _sysctl_check "net.ipv6.conf.default.accept_source_route" "0" "sysctl-no-source-route-v6-default"
  _sysctl_check "net.ipv4.conf.all.secure_redirects"        "0" "sysctl-no-secure-redirects"
  _sysctl_check "net.ipv4.conf.default.secure_redirects"    "0" "sysctl-no-secure-redirects-default"
  if [[ "$profile" == "work" ]]; then
  # bridge-nf: WARN if br_netfilter module not loaded (reboot activates only when persistence file exists)
  for _item in \
    "net.bridge.bridge-nf-call-iptables|sysctl-bridge-nf-iptables|reboot or: modprobe br_netfilter && sysctl --system" \
    "net.bridge.bridge-nf-call-ip6tables|sysctl-bridge-nf-ip6tables|br_netfilter not loaded — IPv6 NetworkPolicy enforcement broken for OVN-K"; do
    _key="${_item%%|*}"; _rest="${_item#*|}"; _label="${_rest%%|*}"; _loaded_warn="${_rest#*|}"
    _val=$(_sysctl -n "$_key" 2>/dev/null) || true
    if [[ "$_val" == "1" ]]; then record "$_label" "PASS"
    elif [[ -z "$_val" ]]; then
      if [[ ! -f /etc/modules-load.d/br_netfilter.conf ]]; then
        record "$_label" "WARN" \
          "br_netfilter not loaded AND persistence file missing — reboot will NOT fix this; run: make apply CHUNK=sys_sysctl"
      else
        record "$_label" "WARN" "$_loaded_warn"
      fi
    else record "$_label" "FAIL" "$_key=$_val expected 1"; fi
  done
  fi
  _ipv6_fwd_expected=$(awk -F' *= *' '/^net\.ipv6\.conf\.all\.forwarding/{print $2}' /etc/sysctl.d/90-hardening.conf 2>/dev/null || true)
  _sysctl_check "net.ipv6.conf.all.forwarding" "${_ipv6_fwd_expected:-1}" "sysctl-ipv6-forwarding"

  # vsyscall=none kernel param — vsyscall page at 0xffffffffff600000 is a fixed-address ROP gadget
  # source (gettimeofday/time/getcpu entries); FAIL in pre-reboot window when configured but not active
  if grep -q 'vsyscall=none' /proc/cmdline 2>/dev/null; then
    record "vsyscall-none" "PASS"
  elif grep -q 'vsyscall=none' /etc/kernel/cmdline 2>/dev/null; then
    record "vsyscall-none" "FAIL" "vsyscall=none in /etc/kernel/cmdline but NOT active in running kernel — vsyscall page at 0xffffffffff600000 mapped (fixed ROP gadget); reboot required"
  else
    record "vsyscall-none" "WARN" "vsyscall=none absent from /proc/cmdline — run: make apply CHUNK=sys_lockdown"
  fi
  # IOMMU kernel param (DMA remapping — vendor-specific; absent = PCIe DMA unprotected until reboot)
  if grep -q 'AuthenticAMD' /proc/cpuinfo 2>/dev/null; then
    # On by default (no kernel argument); /sys/class/iommu lists the active units.
    if compgen -G '/sys/class/iommu/*' >/dev/null; then record "amd-iommu" "PASS"
    else record "amd-iommu" "WARN" "no active IOMMU in /sys/class/iommu — enable IOMMU (AMD-Vi) in firmware"; fi
  fi
  if grep -q 'GenuineIntel' /proc/cpuinfo 2>/dev/null; then
    if grep -q 'intel_iommu=on' /proc/cmdline 2>/dev/null; then record "intel-iommu" "PASS"
    else record "intel-iommu" "WARN" "intel_iommu=on not in cmdline (requires reboot; Intel only)"; fi
  fi
  if grep -q 'iommu=pt' /proc/cmdline 2>/dev/null; then record "iommu-pt" "PASS"
  elif grep -q 'iommu=pt' /etc/kernel/cmdline 2>/dev/null; then record "iommu-pt" "WARN" "iommu=pt in /etc/kernel/cmdline but not active (requires reboot)"; fi
  # Memory safety kernel params
  if grep -q 'init_on_free=1' /proc/cmdline 2>/dev/null; then record "init-on-free" "PASS"
  elif grep -q 'init_on_free=1' /etc/kernel/cmdline 2>/dev/null; then
    record "init-on-free" "WARN" "init_on_free=1 in /etc/kernel/cmdline but not active (requires reboot)"
  fi
  if grep -q 'page_alloc.shuffle=1' /proc/cmdline 2>/dev/null; then record "page-alloc-shuffle" "PASS"
  else record "page-alloc-shuffle" "WARN" "page_alloc.shuffle=1 not in cmdline (requires reboot)"; fi
  # AMD CPU power driver (amd-pstate-epp is default on Fedora 44 + Zen 4)
  if grep -q 'AuthenticAMD' /proc/cpuinfo 2>/dev/null; then
    if [[ -f /sys/devices/system/cpu/cpu0/cpufreq/scaling_driver ]]; then
      _pstate=$(<"/sys/devices/system/cpu/cpu0/cpufreq/scaling_driver")
      if [[ "$_pstate" == "amd-pstate-epp" ]]; then record "amd-pstate-epp" "PASS"
      elif [[ "$_pstate" == "amd-pstate" ]]; then
        record "amd-pstate-epp" "WARN" "guided mode ($_pstate) not EPP — check BIOS CPPC setting"
      elif [[ "$_pstate" == "acpi-cpufreq" ]]; then
        record "amd-pstate-epp" "FAIL" "legacy acpi-cpufreq — kernel regression or BIOS CPPC disabled"
      else record "amd-pstate-epp" "WARN" "driver=$_pstate (unexpected)"; fi
    fi
  fi
  # amdgpu runtime PM (-1=auto is correct; 0=off wastes power)
  if [[ -f /sys/module/amdgpu/parameters/runpm ]]; then
    _runpm=$(<"/sys/module/amdgpu/parameters/runpm")
    if [[ "$_runpm" == "-1" ]]; then record "amdgpu-runpm-auto" "PASS"
    elif [[ "$_runpm" == "0" ]]; then record "amdgpu-runpm-auto" "FAIL" "runpm=0 disables GPU runtime PM"
    else record "amdgpu-runpm-auto" "WARN" "runpm=$_runpm — prefer -1 (ACPI auto)"; fi
  fi
  # Additional sysctl checks (CIS + hardening)
  _sysctl_check "fs.protected_hardlinks"              "1" "sysctl-protected-hardlinks"
  _sysctl_check "fs.protected_symlinks"               "1" "sysctl-protected-symlinks"
  _sysctl_check "fs.protected_fifos"                  "2" "sysctl-protected-fifos"
  _sysctl_check "fs.protected_regular"                "2" "sysctl-protected-regular"
  # sysrq: read expected value from deployed config (system_sysrq in config.yml may override default 0).
  # Hardcoding 0 here would false-FAIL on machines with system_sysrq: 176 (OVN-K kernel debugging).
  _sysrq_expected=$(awk -F' *= *' '/^kernel\.sysrq/{print $2}' /etc/sysctl.d/90-hardening.conf 2>/dev/null || true)
  _sysctl_check "kernel.sysrq" "${_sysrq_expected:-0}" "sysctl-sysrq-disabled"
  # kernel.panic: read expected value from deployed config (system_kernel_panic defaults to 0 in default.config.yml)
  _panic_expected=$(awk -F' *= *' '/^kernel\.panic /{print $2}' /etc/sysctl.d/90-hardening.conf 2>/dev/null || true)
  _sysctl_check "kernel.panic" "${_panic_expected:-0}" "sysctl-panic-reboot"
  # kernel.panic_on_oops: read expected value from deployed config (system_kernel_panic_on_oops may override default 0).
  # Hardcoding 1 here would false-FAIL on machines with system_kernel_panic_on_oops: 0 (OVN-K/bpfman debugging).
  _panic_on_oops_expected=$(awk -F' *= *' '/^kernel\.panic_on_oops/{print $2}' /etc/sysctl.d/90-hardening.conf 2>/dev/null || true)
  _sysctl_check "kernel.panic_on_oops" "${_panic_on_oops_expected:-0}" "sysctl-panic-on-oops"
  # accept_ra: read expected value from deployed config (system_ipv6_accept_ra in config.yml may override default 0).
  _accept_ra_expected=$(awk -F' *= *' '/^net\.ipv6\.conf\.all\.accept_ra/{print $2}' /etc/sysctl.d/90-hardening.conf 2>/dev/null || true)
  _sysctl_check "net.ipv6.conf.all.accept_ra" "${_accept_ra_expected:-0}" "sysctl-no-accept-ra"
  _accept_ra_default_expected=$(awk -F' *= *' '/^net\.ipv6\.conf\.default\.accept_ra/{print $2}' /etc/sysctl.d/90-hardening.conf 2>/dev/null || true)
  _sysctl_check "net.ipv6.conf.default.accept_ra" "${_accept_ra_default_expected:-0}" "sysctl-no-accept-ra-default"
  _sysctl_check "net.ipv4.conf.all.rp_filter"         "2" "sysctl-rp-filter"
  _sysctl_check "net.ipv4.conf.default.rp_filter"     "2" "sysctl-rp-filter-default"
  _sysctl_check "net.ipv4.tcp_rfc1337"                "1" "sysctl-tcp-rfc1337"
  _sysctl_check "net.ipv4.conf.all.log_martians"            "1" "sysctl-log-martians"
  _sysctl_check "net.ipv4.conf.default.log_martians"        "1" "sysctl-log-martians-default"
  _sysctl_check "net.ipv4.icmp_echo_ignore_broadcasts"      "1" "sysctl-icmp-no-echo-broadcast"
  _sysctl_check "net.ipv4.icmp_ignore_bogus_error_responses" "1" "sysctl-icmp-no-bogus-error"
  _ip_fwd_expected=$(awk -F' *= *' '/^net\.ipv4\.ip_forward/{print $2}' /etc/sysctl.d/90-hardening.conf 2>/dev/null || true)
  _sysctl_check "net.ipv4.ip_forward" "${_ip_fwd_expected:-1}" "sysctl-ip-forward"
  if [[ "$profile" == "work" ]]; then
  # nf_conntrack_max: module-gated sysctl — WARN if nf_conntrack not yet loaded, FAIL if loaded but wrong
  _nfct=$(_sysctl -n net.netfilter.nf_conntrack_max 2>/dev/null) || true
  if [[ -z "$_nfct" ]]; then record "sysctl-conntrack-max" "WARN" "nf_conntrack module not loaded (net.netfilter.nf_conntrack_max unavailable)"
  elif [[ "$_nfct" -ge "524288" ]]; then record "sysctl-conntrack-max" "PASS"
  else record "sysctl-conntrack-max" "FAIL" "net.netfilter.nf_conntrack_max=$_nfct expected >=524288"; fi
  _sysctl_check "net.core.rmem_max"                    "16777216" "sysctl-rmem-max"
  _sysctl_check "net.core.wmem_max"                    "16777216" "sysctl-wmem-max"
  fi
  _sysctl_check "vm.max_map_count"                     "1048576"  "sysctl-vm-max-map-count"
  _sysctl_check "net.ipv6.conf.all.use_tempaddr"       "2"        "sysctl-ipv6-tempaddr"
  _sysctl_check "net.ipv6.conf.default.use_tempaddr"   "2"        "sysctl-ipv6-tempaddr-default"

  # kernel-cmdline persistence (new kernels inherit from /etc/kernel/cmdline)
  # File is 0644 root-owned; no elevated privilege required. System scope (skipped by --user-only);
  # the guard makes this a no-op on hosts where the file is absent.
  if [[ -f /etc/kernel/cmdline ]]; then
    _kcmd=$(<"/etc/kernel/cmdline")
    _kcmd_ok=true
    [[ "$_kcmd" == *"vsyscall=none"* ]]       || _kcmd_ok=false
    [[ "$_kcmd" == *"page_alloc.shuffle=1"* ]] || _kcmd_ok=false
    if $_init_on_free && [[ "$_kcmd" != *"init_on_free=1"* ]]; then _kcmd_ok=false; fi
    [[ -z "$_lockdown_intended" || "$_kcmd" == *"lockdown=${_lockdown_intended}"* ]] || _kcmd_ok=false
    if grep -q "GenuineIntel" /proc/cpuinfo 2>/dev/null; then
      [[ "$_kcmd" == *"intel_iommu=on"* ]]     || _kcmd_ok=false
    fi
    grep -q 'iommu=pt' /proc/cmdline 2>/dev/null && { [[ "$_kcmd" == *"iommu=pt"* ]] || _kcmd_ok=false; }
    if $_kcmd_ok; then record "kernel-cmdline" "PASS"
    else record "kernel-cmdline" "FAIL" "security params missing from /etc/kernel/cmdline — new kernels may lack hardening"; fi
    unset _kcmd _kcmd_ok
  fi

fi
unset _csb_non_fedora _is_rhel

# ---- File-gated checks (run always; silently skip where system role was not run) ----
# These files ARE deployed by the system role in Fedora/Rocky/Debian container CI;
# [[ -f ]] guards make them no-ops on macOS and container scenarios without the system role.

# kernel module blacklist — always-present entries (n_hdlc, dccp/rds/tipc CIS 3.4.x); vivid/usb_storage skipped
if [[ -f /etc/modprobe.d/hardening.conf ]]; then
  if grep -q '^blacklist n_hdlc' /etc/modprobe.d/hardening.conf && \
     grep -q '^install dccp /bin/false' /etc/modprobe.d/hardening.conf && \
     grep -q '^install rds /bin/false' /etc/modprobe.d/hardening.conf && \
     grep -q '^install tipc /bin/false' /etc/modprobe.d/hardening.conf; then
    record "modprobe-hardening" "PASS"
  else record "modprobe-hardening" "FAIL" "modprobe hardening not deployed or missing key blacklist entries"; fi
elif $IS_LINUX && ! $USER_ONLY && [[ -z "$CONTAINER" ]]; then
  record "modprobe-hardening" "FAIL" "/etc/modprobe.d/hardening.conf missing — run: make apply CHUNK=sys_sysctl"
fi

# NM conf.d content checks — file-gated; silently skip on macOS or where system role was not run
if [[ -f /etc/NetworkManager/conf.d/99-dns.conf ]]; then
  # Not deployed on any CSB tier (csb_detected): a leftover file from an earlier run is removed by the next make apply CHUNK=sys_remote_access.
  # The resolv.conf stub link is still enforced on hybrid Fedora CSB (see resolv-stub).
  if grep -q '^dns=systemd-resolved' /etc/NetworkManager/conf.d/99-dns.conf; then
    record "nm-dns-resolved" "PASS"
  elif $CSB_HOST; then record "nm-dns-resolved" "WARN" "not managed on CSB — NM dns=systemd-resolved override is removed by make apply CHUNK=sys_remote_access (Fedora already uses resolved)"
  else record "nm-dns-resolved" "FAIL" "NM dns=systemd-resolved not configured (/etc/NetworkManager/conf.d/99-dns.conf)"; fi
fi
if [[ -f /etc/NetworkManager/conf.d/99-wifi-powersave.conf ]]; then
  if grep -q '^wifi.powersave=2' /etc/NetworkManager/conf.d/99-wifi-powersave.conf; then
    record "nm-wifi-powersave" "PASS"
  elif $CSB_HOST; then record "nm-wifi-powersave" "WARN" "leftover on CSB (IT manages NM power policy) — make apply CHUNK=sys_remote_access removes it"
  else record "nm-wifi-powersave" "WARN" "WiFi power saving not disabled (/etc/NetworkManager/conf.d/99-wifi-powersave.conf)"; fi
fi
if [[ -f /etc/NetworkManager/conf.d/tailscale.conf ]]; then
  if grep -q 'interface-name:tailscale' /etc/NetworkManager/conf.d/tailscale.conf; then
    record "nm-tailscale-unmanaged" "PASS"
  else record "nm-tailscale-unmanaged" "FAIL" "tailscale.conf missing or incomplete (/etc/NetworkManager/conf.d/tailscale.conf) — NM may manage kind/OVN/Tailscale interfaces; run: make apply CHUNK=sys_remote_access"; fi
fi
if [[ -f /etc/NetworkManager/conf.d/99-dhcp-privacy.conf ]]; then
  if grep -q '^ipv4.dhcp-send-hostname=false' /etc/NetworkManager/conf.d/99-dhcp-privacy.conf; then
    record "nm-dhcp-privacy" "PASS"
  else record "nm-dhcp-privacy" "WARN" "DHCP hostname privacy not configured (/etc/NetworkManager/conf.d/99-dhcp-privacy.conf) — run: make apply CHUNK=sys_remote_access"; fi
fi

# resolved.conf.d/99-dot.conf content check (file-gated; silently skips on macOS or where system role was not run)
if [[ -f /etc/systemd/resolved.conf.d/99-dot.conf ]]; then
  if grep -qE '^DNSOverTLS=(yes|true|opportunistic|no|false)$' /etc/systemd/resolved.conf.d/99-dot.conf && \
     grep -qE '^Domains=~\.' /etc/systemd/resolved.conf.d/99-dot.conf; then
    record "resolved-dot-conf" "PASS"
  else
    record "resolved-dot-conf" "FAIL" "99-dot.conf missing a valid DNSOverTLS= value or Domains=~. directive — run: make apply CHUNK=sys_time_dns"
  fi
fi

# resolved.conf.d/98-llmnr.conf content check — file-gated; silently skips on macOS or where system role was not run
if [[ -f /etc/systemd/resolved.conf.d/98-llmnr.conf ]]; then
  # expected values follow system_resolved_llmnr / system_resolved_multicast_dns, read at the top
  if grep -qxF "LLMNR=$_llmnr_exp" /etc/systemd/resolved.conf.d/98-llmnr.conf && \
     grep -qxF "MulticastDNS=$_mdns_exp" /etc/systemd/resolved.conf.d/98-llmnr.conf; then
    record "llmnr-disabled" "PASS"
  else
    record "llmnr-disabled" "FAIL" "98-llmnr.conf missing LLMNR=$_llmnr_exp or MulticastDNS=$_mdns_exp"
  fi
elif $IS_LINUX && ! $USER_ONLY && [[ -z "$CONTAINER" ]]; then
  if $CSB_HOST && ! grep -qiE '^ID=fedora' /etc/os-release 2>/dev/null; then record "llmnr-disabled" "WARN" "skipped on RHEL CSB — IT manages resolved config"
  else record "llmnr-disabled" "FAIL" "/etc/systemd/resolved.conf.d/98-llmnr.conf not deployed — run: make apply CHUNK=sys_time_dns"; fi
fi

# StaleRetentionSec= in the same drop-in: expired answers still serve when no upstream answers (NetBird's match-all DNS route
# makes every public lookup depend on its tunnel). Any whole number passes: 0 is the owner turning it off.
if [[ -f /etc/systemd/resolved.conf.d/98-llmnr.conf ]]; then
  if grep -qE '^StaleRetentionSec=[0-9]+$' /etc/systemd/resolved.conf.d/98-llmnr.conf; then
    record "resolved-stale-cache" "PASS"
  else
    record "resolved-stale-cache" "FAIL" "98-llmnr.conf has no StaleRetentionSec= line — run: make apply CHUNK=sys_time_dns"
  fi
elif $IS_LINUX && ! $USER_ONLY && [[ -z "$CONTAINER" ]] && $CSB_HOST && ! grep -qiE '^ID=fedora' /etc/os-release 2>/dev/null; then
  record "resolved-stale-cache" "WARN" "skipped on RHEL CSB — IT manages resolved config"
fi

# --only: a selected check that never ran (not applicable here, or needs root/--system-only) is SKIP, which fails the run
if [[ -n "$ONLY" ]]; then
  IFS=, read -r -a _only_names <<< "$ONLY_LIST"
  for _only_name in "${_only_names[@]}"; do
    [[ "$ONLY_SEEN" == *",$_only_name,"* ]] && continue
    # Linux-only checks (tmpfiles, podman registries, getent login shell, distrobox) have nothing to verify on macOS
    if ! $IS_LINUX && [[ " claude-privacy-tmpfiles fqin-enforcement containers-policy login-shell-zsh distrobox-container " == *" $_only_name "* ]]; then
      $JSON || printf 'N/A   %s (Linux-only check; nothing to verify on macOS)\n' "$_only_name"
      continue
    fi
    # macOS-only checks have nothing to verify on Linux
    if $IS_LINUX && [[ " podman-machine docker-shim macos-dev-tools macos-launcher macos-launcher-jobs macos-zshenv-path macos-launchd-ssh-auth-sock macos-launchd-path aerospace-running aerospace-config macos-sketchybar macos-borders macos-widgets macos-agent-layout macos-git-difftool macos-remote-access macos-firewall macos-always-on macos-auto-updates macos-hostname macos-screen macos-screen-lock tailscaled-daemon usr-local-bin macos-aerospace-app podman-machine-registry-login " == *" $_only_name "* ]]; then
      $JSON || printf 'N/A   %s (macOS-only check; nothing to verify on Linux)\n' "$_only_name"
      continue
    fi
    record "$_only_name" "SKIP" "check did not run on this box (not applicable, or needs root)"
  done
fi

# ---- Output ----
if $JSON; then
  printf '{"results":[%s],"failures":%d,"warns":%d}\n' "$(IFS=,; printf '%s' ${RESULTS[@]+"${RESULTS[*]}"})" "$FAILURES" "$WARNS"
else
  total=${#RESULTS[@]}
  passes=$((total - FAILURES - WARNS - SKIPS))
  if [[ $FAILURES -gt 0 ]]; then
    printf "\n--- %d PASS / %d WARN / ${F}%d FAIL${R} / %d SKIP (total %d) ---\n" "$passes" "$WARNS" "$FAILURES" "$SKIPS" "$total"
  else
    printf "\n--- %d PASS / %d WARN / %d SKIP (total %d) ---\n" "$passes" "$WARNS" "$SKIPS" "$total"
  fi
fi
exit $(( FAILURES > 0 || ONLY_NOT_PASS > 0 ? 1 : 0 ))
