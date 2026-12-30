#!/bin/sh
# laptop-launchd-load: loads every LaunchAgent in ~/.local/share/laptop-setup/launchd that is neither loaded nor disabled
# (launchctl disable). com.laptop-setup.launcher runs it at login; roles/common/tasks/launchd-setup.yml says why.
# Exits 1 when a job did not load; its log is ~/.local/state/log/launchd-launcher.log.
set -u
launchctl=${LAPTOP_LAUNCHCTL:-/bin/launchctl} # tests stub it
domain=gui/$(id -u)
disabled=$("$launchctl" print-disabled "$domain" 2>/dev/null)
rc=0

for plist in "$HOME"/.local/share/laptop-setup/launchd/*.plist; do
  [ -f "$plist" ] || continue
  label=${plist##*/}
  label=${label%.plist}
  # older macOS prints "true" where newer prints "disabled"
  case $disabled in
    *"\"$label\" => disabled"* | *"\"$label\" => true"*) continue ;;
  esac
  for try in 1 2 3; do
    if "$launchctl" print "$domain/$label" >/dev/null 2>&1; then continue 2; fi
    if error=$("$launchctl" bootstrap "$domain" "$plist" 2>&1); then
      echo "$(date '+%F %T') loaded $label"
      continue 2
    fi
    [ "$try" = 3 ] || sleep 2
  done
  echo "$(date '+%F %T') could not load $label: $error"
  rc=1
done
exit "$rc"
