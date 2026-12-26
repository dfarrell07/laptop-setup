#!/bin/bash
# Ansible managed (roles/packages) — daily user-space updates run by laptop-user-update.timer: allowlisted npm global
# packages (Codex) to their latest release, pipx apps other than the role-pinned ones, and the distrobox dev container's
# packages. Each step logs to the journal (journalctl --user -t laptop-user-update); any failed step fails the unit,
# which the status bar shows as UPD. On macOS the launchd agent com.laptop-setup.user-update runs it with no container
# argument and LAPTOP_UPDATE_PATH set to Homebrew's bin, logging to ~/.local/state/log/laptop-user-update.log.
# Not here, on purpose: SHA256- or GOSUMDB-pinned tools (packages role pins) change only through reviewed pin bumps;
# Claude Code and agy update themselves.
set -u
# System tools only: a package that npm just linked into ~/.npm-global/bin must not shadow podman or pipx below.
PATH=${LAPTOP_UPDATE_PATH:-/usr/bin:/bin}
container=${1:-}
prefix=$HOME/.npm-global
failed=()
step_rc=0

step() {
  local name=$1 rc
  shift
  echo "== $name: $*"
  "$@"
  rc=$?
  step_rc=$rc
  if ((rc == 0)); then
    echo "== $name: ok"
  else
    echo "== $name: FAILED (exit $rc)"
    failed+=("$name")
  fi
}

read -r -a npm_allow <<<"${LAPTOP_UPDATE_NPM:-}"
if ((${#npm_allow[@]})) && command -v npm >/dev/null && [[ -d $prefix/lib/node_modules ]]; then
  # Only the allowlisted global packages (LAPTOP_UPDATE_NPM) move to their latest public-registry release: one installed
  # from git or an internal registry must not be replaced by a same-named public package. `npm update -g` keeps a caret
  # range that never leaves a 0.x minor (Codex is 0.x), so this installs name@latest. No user or global npmrc (a project
  # registry or scoped override must not become the update source), no lifecycle scripts; npm checks each archive
  # against its registry integrity. npm refuses one file for both configs, so the global one is a separate empty file.
  npm_global_config=$(mktemp)
  trap 'rm -f "$npm_global_config" "$npm_global_config.err"' EXIT
  export NPM_CONFIG_USERCONFIG=/dev/null NPM_CONFIG_GLOBALCONFIG=$npm_global_config
  npm_args=(--global "--prefix=$prefix" --registry=https://registry.npmjs.org)
  # Parseable lines are path:name@wanted:name@current:name@latest:location; exit 1 also means "something is outdated".
  outdated=$(npm outdated "${npm_args[@]}" --parseable 2>"$npm_global_config.err")
  rc=$?
  if ((rc != 0)) && [[ -z $outdated ]]; then
    echo "== npm: FAILED to check for updates (exit $rc): $(head -c 500 "$npm_global_config.err")"
    failed+=(npm)
  else
    npm_updates=()
    while IFS=: read -r _ _ current latest _; do
      name=${latest%@*}
      [[ -n $latest && $current != "$latest" ]] || continue
      [[ " ${npm_allow[*]} " == *" $name "* ]] || continue
      # Never move back: a prerelease (codex@alpha) newer than `latest` stays (sort -V ranks it above its release),
      # except that a prerelease moves to its own final release.
      cur=${current##*@} lat=${latest##*@}
      [[ $lat == *-* && $cur != *-* ]] && continue  # a mis-tagged prerelease `latest` never replaces a release
      if [[ ! ($lat != *-* && $cur == "$lat"-*) ]]; then
        [[ $(printf '%s\n' "$cur" "$lat" | sort -V | tail -1) == "$cur" ]] && continue
      fi
      npm_updates+=("$latest")
    done <<<"$outdated"
    if ((${#npm_updates[@]})); then
      step npm npm install "${npm_args[@]}" --ignore-scripts --no-audit --no-fund "${npm_updates[@]}"
    else
      echo "== npm: ${npm_allow[*]} current"
    fi
  fi
  rm -f "$npm_global_config" "$npm_global_config.err"
  trap - EXIT
  unset NPM_CONFIG_USERCONFIG NPM_CONFIG_GLOBALCONFIG
fi

if command -v pipx >/dev/null; then
  # Apps the packages role pins (LAPTOP_UPDATE_PIPX_SKIP) are skipped: the role would reinstall the pin on its next run.
  read -r -a pipx_skip <<<"${LAPTOP_UPDATE_PIPX_SKIP:-}"
  if ((${#pipx_skip[@]})); then
    step pipx pipx upgrade-all --skip "${pipx_skip[@]}"
  else
    step pipx pipx upgrade-all
  fi
fi

container_rc=1
if [[ -n $container ]] && command -v distrobox >/dev/null && command -v podman >/dev/null; then
  podman_out=$(podman container exists "$container" 2>&1)
  container_rc=$?  # 1: no such container, nothing to update; anything above is an error of podman's own (125)
  if ((container_rc > 1)); then
    echo "== distrobox: FAILED to look for $container (podman exit $container_rc): ${podman_out:0:500}"
    failed+=(distrobox)
  fi
fi
if ((container_rc == 0)); then
  was_running=$(podman container inspect --format '{{.State.Running}}' "$container" 2>/dev/null)
  # Bounded well below the unit's TimeoutStartSec (1h) so the job ends by itself. When systemd had to end it on 2026-12-16
  # (a dnf transaction slowed by heavy host load), it SIGTERMed and then SIGABRTed (core dump) the conmon of the
  # `podman exec` session, which sat in the unit's cgroup. The step runs in its own scope instead, so stopping the unit
  # never touches the container's processes, while a hung npm or pipx step is still killed with the unit. (Its output
  # is filed under the scope in the journal: read it with `-t laptop-user-update`, not `-u`.) A manual run without the
  # user bus (no XDG_RUNTIME_DIR) skips the scope.
  scope=()
  command -v systemd-run >/dev/null && [[ -n ${XDG_RUNTIME_DIR:-} ]] && scope=(systemd-run --user --scope --quiet --)
  # ${scope[@]+...}: an empty array is unbound under set -u in bash 3.2
  step distrobox ${scope[@]+"${scope[@]}"} timeout --kill-after=30 "${LAPTOP_UPDATE_CONTAINER_TIMEOUT:-30m}" distrobox upgrade "$container"
  if ((step_rc == 124 || step_rc == 137)); then
    # Most likely the timeout (or its kill after 30 s) stopped only the client. The dnf transaction inside is left to
    # finish: killing an rpm transaction midway leaves a half-applied rpmdb, and stopping the container would do the
    # same. Check it with `distrobox enter $container -- dnf history list`; a duplicate-package problem in `dnf check`
    # is repaired as root inside the container.
    echo "== distrobox: timed out or killed (exit $step_rc); the container's own dnf may still be running and is left alone (container not stopped)"
  elif [[ $was_running != true && $(podman container inspect --format '{{len .ExecIDs}}' "$container" 2>/dev/null) == 0 ]]; then
    # The upgrade starts a stopped container; stop it again unless someone entered it meanwhile.
    podman stop --time 10 "$container" >/dev/null 2>&1 || true
  fi
fi

if ((${#failed[@]})); then
  echo "FAILED: ${failed[*]}"
  exit 1
fi
echo "All user-space updates succeeded"
