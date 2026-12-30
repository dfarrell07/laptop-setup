#!/bin/sh
# laptop-launchd-load: loads every LaunchAgent in ~/.local/share/laptop-setup/launchd that is neither loaded nor disabled
# (launchctl disable). com.laptop-setup.launcher runs it at login; roles/common/tasks/launchd-setup.yml says why.
# Exits 1 when a job did not load; its log is ~/.local/state/log/launchd-launcher.log.
set -u
launchctl=${LAPTOP_LAUNCHCTL:-/bin/launchctl} # tests stub it
domain=gui/$(id -u)
disabled=$("$launchctl" print-disabled "$domain" 2>/dev/null)
rc=0

# the ssh-agent env job first: it points SSH_AUTH_SOCK, which the sessions that later jobs start inherit, at the agent
dir=$HOME/.local/share/laptop-setup/launchd
set -- "$dir"/*.ssh-agent.env.plist
for plist in "$dir"/*.plist; do
  case $plist in *.ssh-agent.env.plist) ;; *) set -- "$@" "$plist" ;; esac
done

# Each job once, then again only those that failed
for try in 1 2 3; do
  left=$#
  while [ "$left" -gt 0 ]; do
    plist=$1
    shift
    left=$((left - 1))
    [ -f "$plist" ] || continue
    label=${plist##*/}
    label=${label%.plist}
    # older macOS prints "true" where newer prints "disabled"
    case $disabled in
      *"\"$label\" => disabled"* | *"\"$label\" => true"*) continue ;;
    esac
    if "$launchctl" print "$domain/$label" >/dev/null 2>&1; then continue; fi
    if error=$("$launchctl" bootstrap "$domain" "$plist" 2>&1); then
      echo "$(date '+%F %T') loaded $label"
    elif [ "$try" = 3 ]; then
      echo "$(date '+%F %T') could not load $label: $error"
      rc=1
    else
      set -- "$@" "$plist"
    fi
  done
  [ "$#" -gt 0 ] && [ "$try" != 3 ] || break
  sleep 2
done
exit "$rc"
