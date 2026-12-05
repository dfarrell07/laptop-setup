# shellcheck shell=sh
# yubikey-lib.sh: the one place that decides which YubiKey a vault step uses. POSIX sh: the vault scripts source it,
# and scripts/vault-shared.sh copies it into the generated scripts/vault-pass.sh, which runs on its own.
#
# The rule everywhere: use the enrolled keys that are plugged in, never name an unplugged one to age. age walks the
# identities it is given in order, and age-plugin-yubikey asks "insert YubiKey <serial>" (press 1 / 2) for each one it
# cannot reach, so every decrypt gets only the identity stubs of plugged-in enrolled keys, in a fixed order (the
# order age-plugin-yubikey lists them), and age uses the first whose stanza matches (one PIN, one touch). With none
# plugged in, one message names the accepted keys and the step waits for one (YUBIKEY_WAIT seconds, default 300,
# only when stderr is a terminal) instead of asking anything.

# gpg's scdaemon can hold the YubiKey's smart-card (CCID) interface; the age plugin then lists no identity and its PIV
# decrypt fails at once. gpgconf --kill only asks scdaemon to exit, so this waits up to a second for it to go;
# gpg-agent starts it again on demand. ykman's OTP touch and ssh's FIDO signing use other interfaces.
yk_release() {
  if command -v gpgconf >/dev/null 2>&1 && gpgconf --kill scdaemon >/dev/null 2>&1; then
    _yk_n=0
    while [ "$_yk_n" -lt 10 ] && pgrep -u "$(id -u)" -x scdaemon >/dev/null 2>&1; do sleep 0.1; _yk_n=$((_yk_n + 1)); done
  fi
  return 0
}

# Serials of the plugged-in YubiKeys, one per line, ascending (empty without ykman).
yk_plugged_serials() {
  command -v ykman >/dev/null 2>&1 || return 0
  { ykman list --serials 2>/dev/null || true; } | awk '/^[0-9]+$/' | sort -n
  return 0
}

# The serials a recipients file names in its "# YubiKey <serial>, added ..." comments, space-separated.
yk_named_serials() {
  [ -r "$1" ] || return 0
  sed -n 's/^#[[:space:]]*YubiKey \([0-9][0-9]*\).*/\1/p' "$1" | sort -nu | tr '\n' ' ' | sed 's/ $//'
}

# The identity stubs of plugged-in enrolled keys, one per line, in age-plugin-yubikey's order (after any plain age
# keys). Each argument is an identities or a recipients file (a missing file is skipped). With recipients given, a
# plugged-in key counts when its recipient is one of them (a key removed from the vault keeps its stub in the
# identities file but no longer counts); without, when its stub is in an identities file. awk, not grep -f: only identity and recipient lines take part, and grep
# implementations differ on comments and empty patterns.
yk_plugged_ids() {
  for _yk_f in "$@"; do
    shift
    [ ! -r "$_yk_f" ] || set -- "$@" "$_yk_f"
  done
  [ "$#" -gt 0 ] || return 0
  # The files come first; a marker line starts the plugin's output on stdin. A plain age key (AGE-SECRET-KEY-) in an
  # identities file needs no YubiKey and always takes part.
  {
    printf '%s\n' '#yk-plugin-output'
    ! command -v age-plugin-yubikey >/dev/null 2>&1 || age-plugin-yubikey --identity 2>/dev/null || true
  } | awk '
    $0 == "#yk-plugin-output" { p = 1; next }
    !p {
      gsub(/[ \t\r]/, "")
      if ($0 ~ /^AGE-SECRET-KEY-/ && !($0 in seen)) { seen[$0] = 1; print }
      else if ($0 ~ /^AGE-PLUGIN-YUBIKEY-/) stub[$0] = 1
      else if ($0 ~ /^age1/) { rec[$0] = 1; recs = 1 }
      next
    }
    /Recipient:[ \t]*age1/ { r = $NF; sub(/\r$/, "", r); next }
    /^AGE-PLUGIN-YUBIKEY-/ {
      sub(/[ \t\r]+$/, "")
      if ((recs && r != "" ? (r in rec) : ($0 in stub)) && !($0 in seen)) { seen[$0] = 1; print }
      r = ""
    }
  ' "$@" -
  return 0
}

# Prints yk_plugged_ids "$@" once an enrolled key is plugged in. With none: one message naming the keys the recipients
# files accept and what is plugged in, then a check every second, up to YUBIKEY_WAIT seconds when stderr is a terminal
# (none otherwise). Status 1 when it gives up.
yk_wait_ids() {
  _yk_left=${YUBIKEY_WAIT:-300}
  case $_yk_left in '' | *[!0-9]*) _yk_left=300 ;; esac
  [ -t 2 ] || _yk_left=0
  _yk_said=''
  while :; do
    yk_release
    _yk_ids=$(yk_plugged_ids "$@")
    if [ -n "$_yk_ids" ]; then
      [ -z "$_yk_said" ] || printf '>>> YubiKey: found one, continuing\n' >&2
      printf '%s\n' "$_yk_ids"
      return 0
    fi
    if [ -z "$_yk_said" ]; then
      _yk_want=''
      for _yk_f in "$@"; do _yk_want="$_yk_want $(yk_named_serials "$_yk_f")"; done
      # shellcheck disable=SC2086 # split into serials on purpose
      _yk_want=$(printf '%s\n' $_yk_want | sort -nu | tr '\n' ' ' | sed 's/^ *//; s/ $//; s/ / or /g')
      _yk_have=$(yk_plugged_serials | tr '\n' ' ' | sed 's/ $//')
      printf '\n>>> YubiKey: plug in %s (plugged in now: %s)\n' \
        "${_yk_want:+YubiKey }${_yk_want:-an enrolled YubiKey}" "${_yk_have:-none}" >&2
      if [ "$_yk_left" -gt 0 ]; then
        printf '    Waiting up to %ss for it; Ctrl-C stops.\a\n' "$_yk_left" >&2
      fi
      _yk_said=1
    fi
    if [ "$_yk_left" -le 0 ]; then
      _yk_have=$(yk_plugged_serials)
      if [ -n "$_yk_have" ] || ! command -v ykman >/dev/null 2>&1; then
        printf 'ERROR: no enrolled YubiKey answered: none plugged in, or a plugged-in key that is not enrolled needs make vault-add-key on a machine that has joined; an enrolled one whose smart card another program holds needs that program closed (gpgconf --kill scdaemon)\n' >&2
      else
        printf 'ERROR: no enrolled YubiKey is plugged in\n' >&2
      fi
      return 1
    fi
    sleep 1
    _yk_left=$((_yk_left - 1))
  done
}
