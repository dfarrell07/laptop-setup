"""Read-only, unprivileged host notes for machine-state."""
import json
import os
from pathlib import Path
import platform
import re
import shlex
import subprocess


def _note(name, state, evidence, next_step=''):
    return {'name': name, 'state': state, 'evidence': evidence, 'next': next_step}


def _kernel_args(path):
    # Bootloaders add the kernel and initial RAM disk paths at boot.
    # Preserve repeated values for an option (e.g. console=), including order.
    args = {}
    for token in shlex.split(path.read_text(encoding='utf-8')):
        key = token.partition('=')[0]
        if key not in ('BOOT_IMAGE', 'initrd'):
            args.setdefault(key, []).append(token)
    return args


def _installed_kernel(root):
    # /boot may be inaccessible without root. Fedora also keeps kernel images
    # under /usr/lib/modules. Header-only and stale module directories don't count.
    releases = set()
    for dirname, prefix in [('boot', 'vmlinuz-'), ('usr/lib/modules', '')]:
        try:
            for entry in (root / dirname).iterdir():
                if not entry.name.startswith(prefix):
                    continue
                version = entry.name[len(prefix):]
                image = entry if prefix else entry / 'vmlinuz'
                if re.fullmatch(r'[0-9]+\.[0-9]+[A-Za-z0-9._+~-]*', version) and image.is_file():
                    releases.add(version)
        except OSError:
            continue
    # Sort release candidates before the final kernel, and distro build 10 after 9.
    def version_key(release):
        match = re.fullmatch(r'(\d+(?:\.\d+)*)(.*)', release)
        if match is None:
            return (), False, []
        base, suffix = match.groups()
        final = re.search(r'(^|[-.~])rc\d+', suffix) is None
        build = [int(part) if part.isdigit() else part for part in re.split(r'(\d+)', suffix)]
        return tuple(map(int, base.split('.'))), final, build
    return max(releases, key=version_key, default=None)


def _reboot_note(system, root):
    if system != 'Linux':
        return _note('reboot-pending', 'OK', 'n/a (Linux kernel check)')
    observations = []
    state = 'OK'
    try:
        intended = _kernel_args(root / 'etc/kernel/cmdline')
    except FileNotFoundError:
        observations.append('no /etc/kernel/cmdline')
    except (OSError, UnicodeError, ValueError):
        state = 'UNKNOWN'
        observations.append('cannot read configured kernel arguments')
    else:
        try:
            running = _kernel_args(root / 'proc/cmdline')
        except (OSError, UnicodeError, ValueError):
            state = 'UNKNOWN'
            observations.append('cannot read running kernel arguments')
        else:
            if intended == running:
                observations.append('kernel arguments match')
            else:
                state = 'ACTION'
                observations.append('/etc/kernel/cmdline differs from /proc/cmdline')

    latest = _installed_kernel(root)
    current = os.uname().release
    if latest is None:
        observations.append('no readable installed kernel image found')
        if state == 'OK':
            state = 'UNKNOWN'
    elif current != latest:
        state = 'ACTION'
        observations.append(f'running {current}, newest installed {latest}')
    else:
        observations.append(f'running newest installed kernel {latest}')
    next_step = {'ACTION': 'Review the boot configuration and reboot when ready.',
                 'UNKNOWN': 'Inspect the kernel images and command line.'}.get(state, '')
    return _note('reboot-pending', state, ', '.join(observations), next_step)


def _tailscale_note():
    # The CLI queries tailscaled locally. Only emit known BackendState values,
    # never peer, account, address, URL or free-form error fields.
    try:
        result = subprocess.run(['tailscale', 'status', '--json'], timeout=1,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, check=False)
    except FileNotFoundError:
        return _note('tailscale', 'OK', 'n/a (tailscale CLI not installed)')
    except (OSError, subprocess.TimeoutExpired):
        return _note('tailscale', 'UNKNOWN', 'local status unavailable', 'Check the local Tailscale service.')
    try:
        payload = json.loads(result.stdout)
        backend = payload.get('BackendState') if isinstance(payload, dict) else None
    except (ValueError, UnicodeError):
        backend = None
    if backend == 'Running' and result.returncode == 0:
        return _note('tailscale', 'OK', 'BackendState=Running')
    if backend in ('NeedsLogin', 'Stopped'):
        return _note('tailscale', 'ACTION', f'BackendState={backend}', 'Run tailscale up.')
    if backend == 'NeedsMachineAuth':
        return _note('tailscale', 'ACTION', 'BackendState=NeedsMachineAuth', 'Approve this device in Tailscale.')
    if backend in ('Starting', 'NoState'):
        return _note('tailscale', 'UNKNOWN', f'BackendState={backend}', 'Recheck the local Tailscale service.')
    return _note('tailscale', 'UNKNOWN', 'local backend state unavailable', 'Check the local Tailscale service.')


def host_notes(*, system=None, root=Path('/')):
    """Return reboot and Tailscale findings in display order."""
    return [_reboot_note(system or platform.system(), root), _tailscale_note()]
