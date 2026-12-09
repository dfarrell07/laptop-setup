#!/usr/bin/env bash
# write-vault-pass.sh — write scripts/vault-pass.sh, the YubiKey HMAC-SHA1 vault password helper, and its
# vault-pass.sh.sha256 baseline. The helper holds no secret: every machine whose keys share the slot 2 secret
# (make setup-yubikeys) uses this same file, so a new machine writes it here instead of copying it from another.
# Callers: scripts/setup-yubikeys.sh (after programming keys), scripts/vault-import.sh (reusing a vault).
# SECURITY: the helper it writes prints the vault password; never let xtrace record it.
set -euo pipefail
{ set +x; } 2>/dev/null
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
VAULT_PASS_SH="$SCRIPT_DIR/vault-pass.sh"

# Write to a temp file first: never a window where the real file has wrong content or permissions
_tmp=$(mktemp "${VAULT_PASS_SH}.XXXXXX")
trap 'rm -f "$_tmp"' EXIT
chmod 700 "$_tmp"
cat > "$_tmp" << 'VAULTPASS'
#!/bin/bash
# scripts/vault-pass.sh — YubiKey HMAC-SHA1 vault password derivation
# Requires: ykman (yubikey-manager)  Touch YubiKey when its light blinks.
# ykman otp calculate requires hex-encoded challenge; pre-computed from ASCII.
# SECURITY: this script prints the vault password; never let xtrace record it.
unset BASH_ENV
{ set +x; } 2>/dev/null
set -euo pipefail
_CHALRESP_HEX=$(printf '%s' 'ansible-vault-laptop-setup' | od -An -tx1 | tr -d ' \n')
_to=timeout; command -v timeout >/dev/null 2>&1 || _to=gtimeout
# Every programmed key gives the same password, so each plugged-in one whose slot 2 is programmed is tried by serial,
# lowest first; any other key (an old one with nothing on it) is passed over without a word or a touch cue. With none
# plugged in: one message, then a check every second, up to YUBIKEY_WAIT seconds (default 300) when stderr is a terminal.
_left=${YUBIKEY_WAIT:-300}; [[ $_left =~ ^[0-9]+$ ]] || _left=300; [[ -t 2 ]] || _left=0; _said=''
command -v ykman >/dev/null 2>&1 || { echo "ERROR: vault password unavailable: ykman is not installed (make bootstrap)" >&2; exit 1; }
while :; do
  _serials=$(ykman list --serials 2>/dev/null | grep -E '^[0-9]+$' | sort -n || true)
  _tried=''
  for _s in $_serials; do
    # "Slot 2: empty" is a key make setup-yubikeys never programmed: skip it. An unreadable answer is tried anyway.
    ! ykman --device "$_s" otp info 2>/dev/null | grep -qE '^Slot 2: *empty' || continue
    _tried="$_tried $_s"
    printf '\n>>> YubiKey %s: touch it when it blinks (vault password)\n' "$_s" >&2
    "$_to" 20 ykman --device "$_s" otp calculate 2 "$_CHALRESP_HEX" && exit 0
  done
  if [[ -n $_tried ]]; then
    echo "ERROR: vault password unavailable: YubiKey ${_tried# } gave none (no touch within 20 s, or its slot 2 is not the one make setup-yubikeys programmed; ykman message above)" >&2
    exit 1
  fi
  if [[ -n $_serials ]]; then
    echo "ERROR: vault password unavailable: none of the plugged-in YubiKeys (${_serials//$'\n'/, }) has slot 2 programmed by make setup-yubikeys; plug in one that has" >&2
    exit 1
  fi
  if [[ -z $_said ]]; then
    printf '\n>>> YubiKey: plug in a YubiKey programmed by make setup-yubikeys (none is plugged in)\n' >&2
    ((_left == 0)) || printf '    Waiting up to %ss for it; Ctrl-C stops.\a\n' "$_left" >&2
    _said=1
  fi
  ((_left > 0)) || { echo "ERROR: vault password unavailable: no YubiKey plugged in" >&2; exit 1; }
  sleep 1; _left=$((_left - 1))
done
VAULTPASS
mv "$_tmp" "$VAULT_PASS_SH"

# Relative path (basename only), so sha256sum -c works from any clone location
if command -v sha256sum &>/dev/null; then _sha256=(sha256sum); else _sha256=(shasum -a 256); fi
(cd "$SCRIPT_DIR" && "${_sha256[@]}" "$(basename "$VAULT_PASS_SH")" > vault-pass.sh.sha256)
