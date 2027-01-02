#!/usr/bin/env python3
"""Check content of rendered configs and shipped units/hooks (real Ansible engine, no host changes)."""
import ast
import atexit
import contextlib
import getpass
import grp
import importlib.util
import json
import os
import pwd
from pathlib import Path
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import time
import tomllib
import unittest
from unittest.mock import patch

import jinja2
import yaml

ROOT = Path(__file__).resolve().parent.parent
os.environ.pop('XDG_CACHE_HOME', None)  # the bars read the owner count under it: a test sets it itself
ANSIBLE = ROOT / '.venv/bin/ansible-playbook'
SKETCHYBAR_BASH = '/bin/bash'  # the SketchyBar scripts' shebang: bash 3.2 on macOS, so these tests run what the bar runs
if not ANSIBLE.exists():
    ANSIBLE = Path(shutil.which('ansible-playbook'))
# make test-scripts raises this (300 s) because its suites run side by side on a loaded host
TEST_TIMEOUT = int(os.environ.get('LAPTOP_SETUP_TEST_TIMEOUT', '0'))
VARS_FILES = ['default.config.yml', 'group_vars/all/vars.yml'] + [
    f'roles/{role}/defaults/main.yml' for role in ('system', 'dotfiles', 'desktop', 'containers')]

# The macOS bar's disk list, as roles/desktop/tasks/macos_bar.yml computes it
MACOS_BAR_DISKS = next(t for t in yaml.safe_load((ROOT / 'roles/desktop/tasks/macos_bar.yml').read_text())
                       if t['name'] == 'Deploy the SketchyBar bar (macOS)')['vars']['_desktop_macos_bar_disks']

# Two extra clocks for the bar tests (the default is none)
TEAM_CLOCKS = [{'label': 'IN', 'timezone': 'Asia/Kolkata'}, {'label': 'IL', 'timezone': 'Asia/Jerusalem'}]

# name -> (template, extra vars)
CASES = {
    'ssh_seeded': ('roles/dotfiles/templates/ssh_config.j2', {
        'profile': 'work',
        'dotfiles_ssh_work_hosts': [{'host': 'git-a.example.internal'},
                                    {'host': 'git-b.example.internal', 'user': 'git'}],
        'ssh_work_keyscan_hosts': [
            {'host': 'git-a.example.internal', 'fingerprint': 'SHA256:' + 'A' * 43},
            'git-b.example.internal', 'git.example.test']}),
    'ssh_unseeded': ('roles/dotfiles/templates/ssh_config.j2', {
        'profile': 'work',
        'dotfiles_ssh_work_hosts': [{'host': 'git-a.example.internal'},
                                    {'host': 'git-b.example.internal', 'user': 'git'}],
        'ssh_work_keyscan_hosts': [
            {'host': 'git-a.example.internal', 'fingerprint': 'SHA256:placeholder'}]}),
    'ssh_tailscale': ('roles/dotfiles/templates/ssh_config.j2', {
        'profile': 'personal',
        'dotfiles_laptop_tailscale_host': 'alice@laptop.tail',
        'dotfiles_mac_tailscale_host': 'mac-desktop.tail',
        'ssh_port': 722}),
    'policy': ('roles/containers/templates/policy.json.j2', {'is_dnf': True}),
    'containers_conf': ('roles/containers/templates/containers.conf.j2', {}),
    'usbguard': ('roles/system/templates/usbguard-rules.conf.j2', {}),
    'gitconfig': ('roles/dotfiles/templates/gitconfig.j2', {}),
    'gitconfig_name': ('roles/dotfiles/templates/gitconfig.j2', {'dotfiles_user_name': r'DOMAIN\Jéss "JJ" #1; Smith'}),
    'gitconfig_linux': ('roles/dotfiles/templates/gitconfig.j2', {'ansible_facts': {'system': 'Linux'}}),
    'gitconfig_darwin': ('roles/dotfiles/templates/gitconfig.j2', {'ansible_facts': {'system': 'Darwin'}}),
    'sway': ('roles/desktop/templates/sway.config.j2', {}),
    'sway_outputs': ('roles/desktop/templates/sway.config.j2', {
        'desktop_sway_workspace_outputs': [{'workspace': 3, 'output': 'HDMI-A-1'}, {'workspace': '12', 'output': 'DP-4'}]}),
    'sway_agent_layout_off': ('roles/desktop/templates/sway.config.j2', {'desktop_agent_layout_enabled': False}),
    'sway_agent_layout_quoted_off': ('roles/desktop/templates/sway.config.j2', {'desktop_agent_layout_enabled': 'false'}),
    'swaylock': ('roles/desktop/templates/swaylock.config.j2', {}),
    'mako': ('roles/desktop/templates/mako.config.j2', {}),
    'mako_timeout': ('roles/desktop/templates/mako.config.j2', {'desktop_notification_timeout_ms': 8000}),
    'i3': ('roles/desktop/templates/i3.config.j2', {}),
    'i3_agent_layout_off': ('roles/desktop/templates/i3.config.j2', {'desktop_agent_layout_enabled': False}),
    'i3_agent_layout_quoted_off': ('roles/desktop/templates/i3.config.j2', {'desktop_agent_layout_enabled': 'false'}),
    'agent_layout_config': ('roles/desktop/templates/agent-layout-config.json.j2', {
        'desktop_agent_layout': {'projects': [{'name': 'demo', 'paths': ['~/src/demo'], 'workspace': 3}]}}),
    'agent_layout_config_outputs': ('roles/desktop/templates/agent-layout-config.json.j2', {
        'desktop_sway_workspace_outputs': [{'workspace': 3, 'output': 'HDMI-A-1'}, {'workspace': '5', 'output': 'DP-2'},
                                           {'workspace': 'web', 'output': 'DP-3'}, {'workspace': 12, 'output': 'DP-4'},
                                           {'workspace': 23, 'output': 'DP-5'}, {'workspace': 24, 'output': 'DP-6'},
                                           {'workspace': 6, 'output': 'Dell U2720Q'}, {'workspace': 7, 'output': 'eDP-1.2'}]}),
    'agent_layout_config_macos': ('roles/desktop/templates/agent-layout-config.json.j2', {
        'is_macos': True, 'desktop_terminal': 'terminal'}),
    'agent_layout_config_macos_ghostty': ('roles/desktop/templates/agent-layout-config.json.j2', {
        'is_macos': True, 'desktop_terminal': 'ghostty'}),
    'agent_layout_config_macos_alacritty': ('roles/desktop/templates/agent-layout-config.json.j2', {
        'is_macos': True, 'desktop_terminal': 'alacritty'}),
    'sway_pixel': ('roles/desktop/templates/sway.config.j2', {'desktop_wm_titlebars': False}),
    'i3_pixel': ('roles/desktop/templates/i3.config.j2', {'desktop_wm_titlebars': False}),
    'tmux': ('roles/dotfiles/templates/tmux.conf.j2', {}),
    'zshrc': ('roles/dotfiles/templates/zshrc.j2', {
        'packages_gotoolchain': 'local', 'notes_repo_path': '/nonexistent/notes',
        'claude_runtime_config_dir': '/nonexistent/rt', 'claude_work_config_dir': '/nonexistent/w'}),
    'i3status': ('roles/desktop/templates/i3status.conf.j2', {}),
    'i3status_disks': ('roles/desktop/templates/i3status.conf.j2', {
        'desktop_i3status_disks': ['/mnt/My Disk', '/mnt/MyDisk', '/mnt/Données', '/mnt/A"B\\C', '/absent'],
        'ansible_facts': {'mounts': [{'mount': d} for d in ('/mnt/My Disk', '/mnt/MyDisk', '/mnt/Données', '/mnt/A"B\\C')]}}),
    'i3status_clocks': ('roles/desktop/templates/i3status.conf.j2', {
        'desktop_i3status_timezones': TEAM_CLOCKS, 'desktop_i3status_cpu_temp_max': 100,
        'desktop_i3status_cpu_temp_path': '/sys/devices/x/hwmon/hwmon8/temp1_input',
        'desktop_bar_time_format': '%Y-%m-%d "%H:%M:%S"\\'}),
    'bar_status': ('roles/desktop/templates/i3status-bar.sh.j2', {}),
    'bar_status_vm_off': ('roles/desktop/templates/i3status-bar.sh.j2', {'desktop_status_vm': False}),
    # macOS SketchyBar (desktop_macos_bar): a second VPN that is not installed, and / as the one disk
    'sketchybarrc': ('roles/desktop/templates/sketchybarrc.j2', {
        'is_macos': True, '_desktop_macos_bar_disks': MACOS_BAR_DISKS, 'desktop_i3status_disks': ['/', '/tmp', '/Volumes/My Disk/'],
        'desktop_i3status_vpns_extra': [{'name': 'Mullvad', 'command': ['mullvad-missing', 'status'], 'connected': '^Connected'}]}),
    'sketchybar_status': ('roles/desktop/templates/sketchybar-status.sh.j2', {
        'is_macos': True, '_desktop_macos_bar_disks': MACOS_BAR_DISKS, 'desktop_i3status_disks': ['/', '/tmp', '/Volumes/My Disk/'],
        'desktop_i3status_vpns_extra': [{'name': 'Mullvad', 'command': ['mullvad-missing', 'status'], 'connected': '^Connected'}]}),
    'sketchybar_status_vm_off': ('roles/desktop/templates/sketchybar-status.sh.j2', {
        '_desktop_macos_bar_disks': MACOS_BAR_DISKS, 'desktop_status_vm': False}),
    # an accented volume typed in NFC (macOS stores and df prints it in NFD), and a name with a control character
    'sketchybar_status_unicode': ('roles/desktop/templates/sketchybar-status.sh.j2', {
        '_desktop_macos_bar_disks': MACOS_BAR_DISKS,
        'desktop_i3status_disks': ['/', '/Volumes/Données/', '/Volumes/Bell\x07Disk', '/Volumes/Plain',
                                   '/Volumes/Caf\u00e9 \U0001f389']}),
    'sketchybar_workspaces': ('roles/desktop/templates/sketchybar-workspaces.sh.j2', {}),
    'sketchybar_click': ('roles/desktop/templates/sketchybar-click.sh.j2', {}),
    'sketchybar_memory': ('roles/desktop/templates/sketchybar-memory.sh.j2', {}),
    # AeroSpace with the bar on, before and after the packages chunk built SketchyBar
    'aerospace_bar': ('roles/desktop/templates/aerospace.toml.j2', {
        'desktop_environment': 'aerospace', '_desktop_sketchybar_bin': {'stat': {'executable': True}}}),
    'aerospace_bar_unbuilt': ('roles/desktop/templates/aerospace.toml.j2', {
        'desktop_environment': 'aerospace', '_desktop_sketchybar_bin': {'stat': {'exists': False}}}),
    'aerospace_no_ffm': ('roles/desktop/templates/aerospace.toml.j2', {
        'desktop_environment': 'aerospace', '_desktop_sketchybar_bin': {'stat': {'exists': False}},
        'desktop_macos_focus_follows_mouse': False}),
    'aerospace_no_guard': ('roles/desktop/templates/aerospace.toml.j2', {
        'desktop_environment': 'aerospace', '_desktop_sketchybar_bin': {'stat': {'executable': True}},
        'desktop_macos_ffm_fullscreen_guard': False}),
    'aerospace_guard_only': ('roles/desktop/templates/aerospace.toml.j2', {
        'desktop_environment': 'aerospace', '_desktop_sketchybar_bin': {'stat': {'exists': False}}}),
    'audit': ('roles/system/templates/auditd-system.rules.j2', {}),
    'sshd_macos': ('roles/desktop/templates/sshd-macos.conf.j2', {}),
    # what the play keeps on a Mac whose OpenSSH predates ML-KEM
    'sshd_macos_older': ('roles/desktop/templates/sshd-macos.conf.j2', {'_desktop_sshd_algorithms': {
        'KexAlgorithms': ['sntrup761x25519-sha512', 'curve25519-sha256'], 'Ciphers': ['chacha20-poly1305@openssh.com'],
        'MACs': ['hmac-sha2-512-etm@openssh.com'], 'HostKeyAlgorithms': ['ssh-ed25519'],
        'PubkeyAcceptedAlgorithms': ['ssh-ed25519', 'sk-ssh-ed25519@openssh.com']}}),
    'sshd_launchd': ('roles/desktop/templates/sshd-launchd.plist.j2', {}),
    'zshenv': ('roles/dotfiles/templates/zshenv.j2', {'dotfiles_homebrew_prefix': '/opt/homebrew'}),
    'zshenv_machine': ('roles/dotfiles/templates/zshenv.j2', {'dotfiles_homebrew_prefix': '/opt/homebrew',
                                                           'containers_macos_machine_name': "dev vm's"}),
    # podman from PATH (a stub); the hold file path is replaced per test
    'podman_ensure': ('roles/containers/templates/podman-machine-ensure.sh.j2', {
        'containers_podman_bin': 'podman', 'containers_macos_machine_hold_file': '/HOLD-FILE-PLACEHOLDER',
        'containers_macos_machine_trim_stamp': '/TRIM-STAMP-PLACEHOLDER'}),
    'podman_ensure_prune': ('roles/containers/templates/podman-machine-ensure.sh.j2', {
        'containers_podman_bin': 'podman', 'containers_macos_machine_hold_file': '/HOLD-FILE-PLACEHOLDER',
        'containers_macos_machine_trim_stamp': '/TRIM-STAMP-PLACEHOLDER', 'containers_prune_enabled': True,
        'containers_macos_machine_prune_stamp': '/PRUNE-STAMP-PLACEHOLDER'}),
    'podman_ensure_recycle': ('roles/containers/templates/podman-machine-ensure.sh.j2', {
        'containers_podman_bin': 'podman', 'containers_macos_machine_hold_file': '/HOLD-FILE-PLACEHOLDER',
        'containers_macos_machine_trim_stamp': '/TRIM-STAMP-PLACEHOLDER', 'containers_macos_machine_recycle_mb': 12288,
        'containers_macos_machine_recycle_stamp': '/RECYCLE-STAMP-PLACEHOLDER',
        'containers_macos_machine_recycle_locks': ['/LOCK-A-PLACEHOLDER', "/lab locks/it's.lock"]}),
    'podman_ensure_recycle_unguarded': ('roles/containers/templates/podman-machine-ensure.sh.j2', {
        'containers_macos_machine_recycle_mb': 12288, 'containers_macos_machine_recycle_hours': 0}),
    'ssh_agent_plist': ('roles/dotfiles/templates/ssh-agent.plist.j2', {'dotfiles_homebrew_prefix': '/opt/homebrew'}),
    'ssh_auth_sock_plist': ('roles/dotfiles/templates/ssh-auth-sock.plist.j2', {}),
    'ssh_agent_unit': ('roles/dotfiles/templates/ssh-agent.service.j2', {}),
    'auto_apply_plist': ('roles/dotfiles/templates/laptop-auto-apply.plist.j2', {'dotfiles_homebrew_prefix': '/opt/homebrew'}),
    'auto_apply_service': ('roles/dotfiles/templates/laptop-auto-apply.service.j2', {}),
    'auto_apply_timer': ('roles/dotfiles/templates/laptop-auto-apply.timer.j2', {}),
}
# Three VPNs (NetBird on a CSB machine, Tailscale, a Mullvad entry) in the Linux and macOS bars, and the Linux bar with
# the CPU temperature field on (its hwmon index is replaced per test)
THREE_VPNS = {'csb_detected': True, 'desktop_i3status_vpns_extra': [
    {'name': 'Mullvad', 'command': ['mullvad', 'status'], 'connected': '^Connected'}]}
BAR_TEMP_PATH = '/sys/devices/pci0000:00/0000:00:18.3/hwmon/hwmon8/temp1_input'
CASES['bar_status_alert'] = ('roles/desktop/templates/i3status-bar.sh.j2', {'desktop_i3status_vpns_extra': [
    {'name': 'Corp', 'command': ['corpvpn', 'status'], 'connected': '^Up', 'alert_down': True, 'show': 'always'},
    {'name': 'Home', 'command': ['homevpn', 'status'], 'connected': '^Up', 'alert_down': False, 'show': 'always'}]})
CASES['bar_status_vpns'] = ('roles/desktop/templates/i3status-bar.sh.j2', THREE_VPNS)
CASES['bar_status_quote'] = ('roles/desktop/templates/i3status-bar.sh.j2', {'desktop_i3status_vpns_extra': [
    {'name': 'Co"rp\\', 'command': ['corpvpn', 'status'], 'connected': '^Up', 'show': 'always'}]})
CASES['bar_status_extra_vpns'] = ('roles/desktop/templates/i3status-bar.sh.j2', {
    'desktop_i3status_vpn_names': {'Corp-WG': 'Corp', 'office': 'expressvpn'}})
CASES['bar_status_temp'] = ('roles/desktop/templates/i3status-bar.sh.j2', {
    'desktop_i3status_cpu_temp_path': BAR_TEMP_PATH, 'desktop_i3status_cpu_temp_max': 90, 'desktop_status_extra_temps': False})
CASES['bar_status_extra_temps'] = ('roles/desktop/templates/i3status-bar.sh.j2', {
    'desktop_i3status_cpu_temp_path': BAR_TEMP_PATH, 'desktop_i3status_cpu_temp_max': 90})
CASES['bar_status_sep9'] = ('roles/desktop/templates/i3status-bar.sh.j2', {'desktop_i3status_separator_width': 9})
CASES['bar_status_temp98'] = ('roles/desktop/templates/i3status-bar.sh.j2', {
    'desktop_i3status_cpu_temp_path': BAR_TEMP_PATH, 'desktop_i3status_cpu_temp_max': 98, 'desktop_status_extra_temps': False})
CASES['bar_status_temp105'] = ('roles/desktop/templates/i3status-bar.sh.j2', {
    'desktop_i3status_cpu_temp_path': BAR_TEMP_PATH, 'desktop_i3status_cpu_temp_max': 105, 'desktop_status_extra_temps': False})
CASES['sketchybarrc_vpns'] = ('roles/desktop/templates/sketchybarrc.j2', {**CASES['sketchybarrc'][1], **THREE_VPNS})
CASES['sketchybar_status_vpns'] = ('roles/desktop/templates/sketchybar-status.sh.j2', {
    **CASES['sketchybar_status'][1], **THREE_VPNS})
# Entries that share a shown name (A"B reads AB in the bar), and alert_down entries without a `show`
DUP_VPNS = {'desktop_i3status_vpns_extra': [
    {'name': 'AB', 'command': ['abvpn', 'status'], 'connected': '^Up', 'show': 'always'},
    {'name': 'A"B', 'command': ['abvpn2', 'status'], 'connected': '^Up', 'show': 'always'},
    {'name': 'ab', 'command': ['abvpn3', 'status'], 'connected': '^Up'},
    {'name': 'Alarm', 'command': ['alarmvpn', 'status'], 'connected': '^Up', 'alert_down': True}]}
CASES['bar_status_dup_vpns'] = ('roles/desktop/templates/i3status-bar.sh.j2', DUP_VPNS)
CASES['sketchybarrc_dup_vpns'] = ('roles/desktop/templates/sketchybarrc.j2', {**CASES['sketchybarrc'][1], **DUP_VPNS})
CASES['sketchybar_status_dup_vpns'] = ('roles/desktop/templates/sketchybar-status.sh.j2', {
    **CASES['sketchybar_status'][1], **DUP_VPNS})
SSHD_ALGORITHM_VARS = {'KexAlgorithms': 'ssh_kex_algorithms', 'Ciphers': 'ssh_ciphers', 'MACs': 'ssh_macs',
                       'HostKeyAlgorithms': 'ssh_host_key_algorithms', 'PubkeyAcceptedAlgorithms': 'ssh_pubkey_accepted_algorithms'}


def host_sshd_algorithms():
    """The group_vars algorithm lists kept to what this host's ssh -Q lists, as the play does on a Mac; None without an ssh
    that answers or when a list would be empty (sshd -t of the full lists fails on an older OpenSSH, e.g. Ubuntu CI's)."""
    ssh = '/usr/bin/ssh' if Path('/usr/bin/ssh').exists() else shutil.which('ssh')
    if not ssh:
        return None
    group_vars = yaml.safe_load((ROOT / 'group_vars/all/vars.yml').read_text())
    kept = {}
    for kind, var in SSHD_ALGORITHM_VARS.items():
        result = subprocess.run([ssh, '-Q', kind], capture_output=True, text=True)
        wanted = group_vars[var] if isinstance(group_vars[var], list) else group_vars[var].split(',')
        kept[kind] = [a.strip() for a in wanted if a.strip() in result.stdout.split()]
        if result.returncode or not kept[kind]:
            return None
    return kept


BASE = {'real_user_id': 'public-test-user', 'dotfiles_user_name': 'Test User',
        'dotfiles_user_email_work': 'w@example.test', 'dotfiles_user_email_personal': 'p@example.test',
        'dotfiles_github_user': 'testuser', 'ansible_managed': 'Ansible managed'}


def hosts(text):
    """Return {Host pattern line: [directive lines]} preserving order."""
    blocks, current = [], None
    for line in text.splitlines():
        if line.startswith('Host '):
            current = (line, [])
            blocks.append(current)
        elif current and line.strip() and not line.lstrip().startswith('#'):
            current[1].append(line.strip())
    return blocks


VPN_CLIENTS = ('tailscale', 'tailscaled', 'netbird', 'mullvad', 'mullvad-daemon', 'wg', 'wg-quick', 'nmcli', 'openvpn',
               'expressvpn')
HOST_ONLY = VPN_CLIENTS + ('podman',)  # left out of the clean path: a test that has podman go away must not find the host's
_CLEAN_BIN = []


def clean_system_path():
    """A directory of symlinks to /usr/bin and /bin without the VPN clients and podman: the bar tests put it after their
    stubs, so one installed on the host (tailscale here) never answers for a command a test left out or meant as missing."""
    if not _CLEAN_BIN:
        directory = Path(tempfile.mkdtemp(prefix='clean-bin-'))
        atexit.register(shutil.rmtree, directory, True)
        for source in ('/usr/bin', '/bin'):
            for entry in sorted(Path(source).iterdir()):
                if entry.name not in HOST_ONLY and not (directory / entry.name).exists():
                    (directory / entry.name).symlink_to(entry)
        _CLEAN_BIN.append(directory)
    return str(_CLEAN_BIN[0])


class RenderedConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        out = Path(cls.tmp.name)
        tasks = []
        cls.host_algorithms = host_sshd_algorithms()
        cases = dict(CASES)
        if cls.host_algorithms:  # the drop-in this host's sshd -t can parse
            cases['sshd_macos_host'] = ('roles/desktop/templates/sshd-macos.conf.j2',
                                        {'_desktop_sshd_algorithms': cls.host_algorithms})
        # one fact per case and one copy: the template module would start two Python processes per case
        for name, (src, extra) in cases.items():
            tasks.append({'name': f'render {name}', 'vars': extra, 'ansible.builtin.set_fact': {
                f'_{name}': "{{ lookup('ansible.builtin.template', '%s') }}" % (ROOT / src)}})
        tasks.append({'name': 'write them', 'ansible.builtin.copy': {
            'dest': str(out / 'rendered.json'), 'mode': '0600',
            'content': '{{ {%s} | to_json }}' % ', '.join(f"'{name}': _{name}" for name in cases)}})
        play = [{'hosts': 'localhost', 'gather_facts': True, 'gather_subset': ['min'],
                 'vars_files': [str(ROOT / p) for p in VARS_FILES], 'vars': BASE, 'tasks': tasks}]
        (out / 'play.yml').write_text(yaml.safe_dump(play))
        result = subprocess.run(
            [str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(out / 'play.yml')], cwd=ROOT,
            env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
            capture_output=True, text=True, timeout=max(120, TEST_TIMEOUT))
        if result.returncode:
            raise AssertionError(result.stdout + result.stderr)
        for name, text in json.loads((out / 'rendered.json').read_text()).items():
            (out / name).write_text(text)
        cls.out = out

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def read(self, name):
        return (self.out / name).read_text()

    def test_wm_configs_end_by_including_the_users_config_local(self):
        """Hand edits live in config.local, which the managed config includes last so they can add to it."""
        for wm in ('i3', 'sway'):
            with self.subTest(wm=wm):
                lines = [line for line in self.read(wm).splitlines() if line.strip()]
                self.assertEqual(lines[-1], f'include ~/.config/{wm}/config.local')
                self.assertEqual(sum(line.startswith('include ') for line in lines), 1)

    def test_workspace_keys_and_no_duplicate_bindings_in_either_wm(self):
        mac = tomllib.loads(self.read('aerospace_bar'))['mode']['main']['binding']
        for wm in ('sway', 'i3'):
            for name in (wm, wm + '_agent_layout_off'):
                config = self.read(name)
                mode, seen = 'default', set()
                for line in map(str.strip, config.splitlines()):
                    if line.startswith('mode '):
                        mode = line.split()[1]
                    elif line == '}':
                        mode = 'default'
                    elif line.startswith('bindsym '):
                        keys = line.split()[1].lower().replace('$mod', 'mod4').replace('control', 'ctrl')
                        chord = mode, tuple(sorted(keys.split('+')))
                        self.assertNotIn(chord, seen, (name, line))
                        seen.add(chord)
                for n, key in enumerate('1234567890acgimnoptuxyz', 1):
                    ws = str(n) if n <= 10 else f'{n}:{key}'
                    self.assertEqual(mac[f'alt-{key}'], 'workspace ' + (str(n) if n <= 10 else key.upper()))
                    self.assertIn(f'bindsym $mod+{key} workspace number {ws}\n', config)
                    self.assertIn(f'bindsym $mod+Shift+{key} move container to workspace number {ws}\n', config)
                if name == 'i3':
                    self.assertRegex(config, r'bindsym \$mod\+Shift\+r reload; exec --no-startup-id .*/agent-layout daemon --replace\n')
                else:
                    self.assertIn('bindsym $mod+Shift+r reload\n', config)
                bar = config.split('\nbar {\n', 1)[1].split('\n}\n', 1)[0]
                self.assertIn('strip_workspace_numbers yes', bar)
                self.assertNotIn('strip_workspace_name yes', bar)
        self.assertIn('bindsym $mod+Ctrl+r restart\n', self.read('i3'))
        self.assertIn('bindsym $mod+Ctrl+n exec makoctl dismiss\n', self.read('sway'))
        self.assertIn('bindsym $mod+Ctrl+Shift+n exec makoctl dismiss --all\n', self.read('sway'))

    def test_sway_widgets_use_the_python_with_distro_bindings(self):
        launch = next(line for line in self.read('sway').splitlines() if '/linux_widgets.py ' in line)
        self.assertEqual(shlex.split(launch)[:3], ['exec_always', '/usr/bin/python3', '-I'])

    def test_sway_bar_has_no_tray(self):
        """swaybar cannot draw an item's menu, so a click on nm-applet's Wi-Fi icon did nothing; i3bar's tray works."""
        for wm, expected in (('sway', True), ('i3', False)):
            with self.subTest(wm=wm):
                bar = self.read(wm).split('\nbar {\n', 1)[1].split('\n}\n', 1)[0]
                self.assertEqual('tray_output none' in [line.strip() for line in bar.splitlines()], expected)

    def test_agent_layout_rendering_and_feature_toggle(self):
        import json
        config = json.loads(self.read('agent_layout_config'))
        self.assertEqual(config['projects'], [{'name': 'demo', 'paths': ['~/src/demo'], 'workspace': 3}])
        self.assertEqual(config['min_column_width'], 700)
        self.assertTrue(config['follow'] and config['open_shells'] and config['open_started'])
        self.assertEqual(config['terminal'], 'alacritty')
        self.assertEqual(config['outputs'], {})
        # numbered workspace rules carry over, so N:project workspaces follow them; named or out-of-range ones do not
        self.assertEqual(json.loads(self.read('agent_layout_config_outputs'))['outputs'], {
            '3': 'HDMI-A-1', '5': 'DP-2', '12': 'DP-4', '23': 'DP-5'})
        self.assertIn('workspace 3 output HDMI-A-1\n', self.read('sway_outputs'))
        self.assertIn('workspace 12:c output DP-4\n', self.read('sway_outputs'))
        self.assertEqual(json.loads(self.read('agent_layout_config_macos'))['terminal'], 'terminal')  # Terminal.app
        # Ghostty fills its tile to the pixel; Alacritty's cask is disabled on macOS, so Terminal.app stands in
        self.assertEqual(json.loads(self.read('agent_layout_config_macos_ghostty'))['terminal'], 'ghostty')
        self.assertEqual(json.loads(self.read('agent_layout_config_macos_alacritty'))['terminal'], 'terminal')
        for wm in ('sway', 'i3'):
            enabled, disabled = self.read(wm), self.read(wm + '_agent_layout_off')
            self.assertIn('/.local/bin/agent-layout daemon --replace', enabled)
            self.assertIn('bindsym $mod+Ctrl+a exec ', enabled)
            self.assertIn('bindsym $mod+Ctrl+t exec ', enabled)
            self.assertIn('agent-layout tidy\n', enabled)
            self.assertIn('no_focus [title="^agent: "]', enabled)
            self.assertNotIn('agent-layout', disabled)
            self.assertEqual(self.read(wm + '_agent_layout_quoted_off'), disabled)

    @unittest.skipUnless(shutil.which('i3'), 'i3 not installed')
    def test_rendered_i3_config_validates_with_and_without_config_local(self):
        """Runs where i3 is installed (developer hosts; the CI runner has none and skips it)."""
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home)
            config = Path(home) / 'config'
            config.write_text(self.read('i3'))
            for local in (None, 'bindsym Mod4+F12 exec true\n', 'not a command\n'):
                with self.subTest(local=local):
                    path = Path(home) / '.config/i3/config.local'
                    path.unlink(missing_ok=True)
                    if local is not None:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text(local)
                    result = subprocess.run(['i3', '-C', '-c', str(config)], env=env, capture_output=True, text=True,
                                            timeout=30)
                    # A bad config.local must fail: proof the include is read, not silently skipped
                    self.assertEqual(result.returncode, 1 if local == 'not a command\n' else 0,
                                     result.stdout + result.stderr)

    def test_ssh_config_block_order_and_strict_checking(self):
        for name in ('ssh_seeded', 'ssh_unseeded'):
            text = self.read(name)
            blocks = hosts(text)
            patterns = [b[0] for b in blocks]
            self.assertEqual(patterns[-1], 'Host *', name)
            self.assertEqual(patterns[0], 'Host gh gist github.com gist.github.com', name)
            self.assertEqual(len([p for p in patterns if p == 'Host *']), 1)
            # a shared GitHub connection would take later pushes without a touch
            self.assertIn('ControlMaster no', blocks[0][1], name)
            self.assertIn('ControlPath none', blocks[0][1], name)
            star = dict(blocks)['Host *']
            self.assertIn('StrictHostKeyChecking accept-new', star)
            self.assertNotIn('StrictHostKeyChecking yes', star)
            self.assertGreater(text.index('Include ~/.ssh/config.local'), text.index('\nHost *\n'))
        seeded = dict(hosts(self.read('ssh_seeded')))
        self.assertIn('StrictHostKeyChecking yes', seeded['Host git-a.example.internal'])
        self.assertIn('StrictHostKeyChecking yes', seeded['Host git-b.example.internal'])
        unseeded = dict(hosts(self.read('ssh_unseeded')))
        host = 'Host git-a.example.internal'
        self.assertNotIn('StrictHostKeyChecking yes', unseeded[host], host)
        self.assertIn('StrictHostKeyChecking yes', unseeded['Host gh gist github.com gist.github.com'])

    def test_ssh_config_tailscale_strips_user_prefix_for_host_match(self):
        text = self.read('ssh_tailscale')
        blocks = hosts(text)
        patterns = [b[0] for b in blocks]
        self.assertIn('Host laptop.tail mac-desktop.tail', patterns)
        self.assertNotIn('alice@', text)
        self.assertLess(patterns.index('Host laptop.tail mac-desktop.tail'), patterns.index('Host *'))
        ts = dict(blocks)['Host laptop.tail mac-desktop.tail']
        self.assertIn('Port 722', ts)
        self.assertIn('IdentityFile ~/.ssh/id_ed25519_sk', ts)
        if shutil.which('ssh'):
            for target, want_host, want_user in (
                ('alice@laptop.tail', 'laptop.tail', 'alice'),
                ('mac-desktop.tail', 'mac-desktop.tail', None),
            ):
                with self.subTest(target=target):
                    out = subprocess.check_output(
                        ['ssh', '-G', '-F', str(self.out / 'ssh_tailscale'), target],
                        text=True, timeout=15)
                    kv = dict(line.split(None, 1) for line in out.splitlines() if ' ' in line)
                    self.assertEqual(kv.get('port'), '722')
                    self.assertEqual(kv.get('hostname'), want_host)
                    if want_user:
                        self.assertEqual(kv.get('user'), want_user)

    @unittest.skipUnless(shutil.which('zsh'), 'zsh required')
    def test_zshrc_claude_check_base_url_validates_authority(self):
        zshrc = self.read('zshrc')
        start = zshrc.index('claude_check_base_url() {')
        end = zshrc.index('\n}\n', start) + 3
        fn = zshrc[start:end]

        def check(url):
            return subprocess.run(
                ['zsh', '-f', '-c', fn + '\nclaude_check_base_url'],
                env=dict(os.environ, ANTHROPIC_BASE_URL=url),
                capture_output=True, text=True, timeout=15)

        allowed = (
            '',
            'https://api.anthropic.com',
            'https://api.anthropic.com/',
            'https://api.anthropic.com/v1',
            'https://api.anthropic.com:443',
            'https://api.anthropic.com:443/v1/messages',
            'https://us-east5-aiplatform.googleapis.com',
            'https://us-east5-aiplatform.googleapis.com/v1/projects/p/locations/us-east5',
            'https://europe-west4-aiplatform.googleapis.com:443/v1',
            'https://global-aiplatform.googleapis.com/v1',
            'https://a-aiplatform.googleapis.com',
            'https://API.ANTHROPIC.COM/v1',
        )
        for url in allowed:
            with self.subTest(allowed=url):
                res = check(url)
                self.assertEqual(res.returncode, 0, res.stderr)

        blocked = (
            'http://api.anthropic.com',
            'https://evil.com/@api.anthropic.com',
            'https://evil.com?-aiplatform.googleapis.com',
            'https://evil.com#-aiplatform.googleapis.com',
            'https://evil.com\\-aiplatform.googleapis.com',
            'https://evil.com\\@api.anthropic.com',
            'https://api.anthropic.com\\@evil.com',
            'https://api.anthropic.com@evil.com',
            'https://user@api.anthropic.com',
            'https://evil.com@us-east5-aiplatform.googleapis.com',
            'https://-aiplatform.googleapis.com',
            'https://evil.com.-aiplatform.googleapis.com',
            'https://sub.us-east5-aiplatform.googleapis.com',
            'https://api.anthropic.com.evil.com',
            'https://api.anthropic.com:abc',
            'https://api.anthropic.com:',
            'https://api.anthropic.com:443:80',
            'https://api.anthropic.com:0',
            'https://api.anthropic.com:99999',
            'https://',
            'https://api.anthropic.com\nevil',
        )
        for url in blocked:
            with self.subTest(blocked=url):
                res = check(url)
                self.assertNotEqual(res.returncode, 0, f'expected BLOCKED for {url!r}')

    @unittest.skipUnless(shutil.which('zsh'), 'zsh required')
    def test_zshrc_kenv_quotes_safely_and_guards_direnv_allow(self):
        zshrc = self.read('zshrc')
        start = zshrc.index('kenv() {')
        end = zshrc.index('\n}\n', start) + 3
        fn = zshrc[start:end]

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stub_bin = root / 'bin'
            stub_bin.mkdir()
            allow_log = root / 'allow.log'
            status_file = root / 'direnv-status'
            (stub_bin / 'direnv').write_text(
                '#!/bin/sh\n'
                'if [ "$1" = status ]; then cat "$TEST_STATUS_FILE"; exit 0; fi\n'
                'echo "$*" >> "$TEST_ALLOW_LOG"\n'
            )
            (stub_bin / 'direnv').chmod(0o755)
            base_env = dict(
                os.environ,
                PATH=f'{stub_bin}:/usr/bin:/bin',
                TEST_ALLOW_LOG=str(allow_log),
                TEST_STATUS_FILE=str(status_file),
            )

            def run_kenv(cwd, cfg, env=base_env):
                return subprocess.run(
                    ['zsh', '-f', '-c', fn + '\nkenv "$1"', 'zsh', cfg],
                    cwd=cwd, env=env, capture_output=True, text=True, timeout=15)

            def eval_envrc(envrc_path):
                return subprocess.check_output(
                    ['bash', '-c', 'source "$1" && printf "%s" "$KUBECONFIG"', 'bash', str(envrc_path)],
                    text=True, timeout=15)

            # 1. Creating a brand-new .envrc: safely quotes hostile chars and auto-allows.
            proj1 = root / 'proj1'
            proj1.mkdir()
            marker = root / 'pwned'
            status_file.write_text('No .envrc or .env found\n')
            tricky1 = f"/tmp/my kube/it's & | \\1 $(touch {marker}) `touch {marker}` .yaml"
            res = run_kenv(proj1, tricky1)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(allow_log.read_text().splitlines(), ['allow .'])
            self.assertEqual(eval_envrc(proj1 / '.envrc'), tricky1)
            self.assertFalse(marker.exists())

            # 2. Updating an already-allowed .envrc: preserves other lines, handles sed chars, re-allows.
            allow_log.unlink()
            (proj1 / '.envrc').write_text('export OTHER="a\\nb"\nexport KUBECONFIG=old\n# tail without newline')
            status_file.write_text(f'Found RC path {(proj1 / ".envrc").resolve()}\nFound RC allowed 0\n')
            tricky2 = f"/tmp/second|&\\1 'quoted' $(touch {marker})"
            res = run_kenv(proj1, tricky2)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(allow_log.read_text().splitlines(), ['allow .'])
            lines = (proj1 / '.envrc').read_text().splitlines()
            self.assertEqual(lines[0], 'export OTHER="a\\nb"')
            self.assertEqual(lines[-1], '# tail without newline')
            self.assertEqual(sum(ln.startswith('export KUBECONFIG=') for ln in lines), 1)
            self.assertEqual(eval_envrc(proj1 / '.envrc'), tricky2)
            self.assertFalse(marker.exists())

            # 3. Pre-existing unapproved / denied / parent-only-allowed .envrc: never auto-allows.
            for label, status_text in (
                ('unapproved', f'Found RC path {(root / "proj2/.envrc").resolve()}\nFound RC allowed 1\n'),
                ('denied', f'Found RC path {(root / "proj2/.envrc").resolve()}\nFound RC allowed 2\n'),
                ('parent-allowed', f'Found RC path {(root / ".envrc").resolve()}\nFound RC allowed 0\n'),
            ):
                with self.subTest(case=label):
                    allow_log.unlink(missing_ok=True)
                    proj2 = root / 'proj2'
                    proj2.mkdir(exist_ok=True)
                    (proj2 / '.envrc').write_text('echo untrusted\n')
                    status_file.write_text(status_text)
                    res = run_kenv(proj2, '/tmp/safe.kube')
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertFalse(allow_log.exists(), f'kenv must not auto-allow ({label})')
                    self.assertIn('direnv allow', res.stderr)
                    self.assertIn('echo untrusted', (proj2 / '.envrc').read_text())

            # 4. Newline in path is refused without touching .envrc or calling direnv allow.
            allow_log.unlink(missing_ok=True)
            proj3 = root / 'proj3'
            proj3.mkdir()
            res = run_kenv(proj3, '/tmp/a\necho evil')
            self.assertNotEqual(res.returncode, 0)
            self.assertFalse((proj3 / '.envrc').exists())
            self.assertFalse(allow_log.exists())

            # A symlinked .envrc stays a link, and its target keeps its mode.
            proj4 = root / 'proj4'
            proj4.mkdir()
            shared = root / 'shared.envrc'
            shared.write_text('export KUBECONFIG=old\n')
            shared.chmod(0o640)
            (proj4 / '.envrc').symlink_to(shared)
            status_file.write_text(f'Found RC path {proj4.resolve() / ".envrc"}\nFound RC allowed 0\n')
            res = run_kenv(proj4, '/tmp/k4')
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertTrue((proj4 / '.envrc').is_symlink())
            self.assertEqual(shared.stat().st_mode & 0o777, 0o640)
            self.assertEqual(eval_envrc(shared), '/tmp/k4')

            # An unapproved symlinked .envrc is refused: neither the link nor its target changes.
            status_file.write_text('No .envrc or .env found\n')
            shared.write_text('export KUBECONFIG=old\n')
            proj5 = root / 'proj5'
            proj5.mkdir()
            (proj5 / '.envrc').symlink_to(shared)
            res = run_kenv(proj5, '/tmp/k5')
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual(shared.read_text(), 'export KUBECONFIG=old\n')
            self.assertTrue((proj5 / '.envrc').is_symlink())

            # A failed write or an invalid result leaves the original bytes.
            proj6 = root / 'proj6'
            proj6.mkdir()
            big = 'export KUBECONFIG=old\n' + '# filler\n' * 700
            (proj6 / '.envrc').write_text(big)
            fn_limited = 'ulimit -f 1\n' + fn
            res = subprocess.run(['zsh', '-f', '-c', fn_limited + '\nkenv "$1"', 'zsh', '/tmp/k6'], cwd=proj6,
                                 env=base_env, capture_output=True, text=True)
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual((proj6 / '.envrc').read_text(), big)
            self.assertEqual([p.name for p in proj6.iterdir()], ['.envrc'])
            two_line = "export KUBECONFIG='/a\n:/b'\n"
            (proj6 / '.envrc').write_text(two_line)
            res = run_kenv(proj6, '/tmp/k6')
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual((proj6 / '.envrc').read_text(), two_line)

            # 5. Exercise real direnv (in throwaway HOME/XDG) when installed.
            if shutil.which('direnv'):
                dhome = root / 'dhome'
                dproj = root / 'dproj'
                dhome.mkdir()
                dproj.mkdir()
                real_env = {
                    'HOME': str(dhome),
                    'XDG_DATA_HOME': str(dhome / '.local/share'),
                    'XDG_CONFIG_HOME': str(dhome / '.config'),
                    'PATH': os.environ['PATH'],
                }
                (dproj / '.envrc').write_text('export UNTRUSTED=1\n')
                res = run_kenv(dproj, '/tmp/k1', env=real_env)
                self.assertEqual(res.returncode, 0, res.stderr)
                st = subprocess.check_output(['direnv', 'status'], cwd=dproj, env=real_env, text=True)
                self.assertIn('Found RC allowed 1', st)
                subprocess.run(['direnv', 'allow', '.'], cwd=dproj, env=real_env, check=True)
                res = run_kenv(dproj, "/tmp/k2 it's|&\\1", env=real_env)
                self.assertEqual(res.returncode, 0, res.stderr)
                st = subprocess.check_output(['direnv', 'status'], cwd=dproj, env=real_env, text=True)
                self.assertIn('Found RC allowed 0', st)
                self.assertEqual(eval_envrc(dproj / '.envrc'), "/tmp/k2 it's|&\\1")
                dnew = root / 'dnew'
                dnew.mkdir()
                res = run_kenv(dnew, '/tmp/k3', env=real_env)
                self.assertEqual(res.returncode, 0, res.stderr)
                st = subprocess.check_output(['direnv', 'status'], cwd=dnew, env=real_env, text=True)
                self.assertIn('Found RC allowed 0', st)

    def test_policy_json_registry_allowlist(self):
        import json
        policy = json.loads(self.read('policy'))
        self.assertEqual(policy['default'], [{'type': 'reject'}])
        unsigned = ('registry.fedoraproject.org', 'quay.io', 'docker.io', 'ghcr.io', 'registry.k8s.io', 'gcr.io',
                    'registry.ci.openshift.org', 'mcr.microsoft.com', 'public.ecr.aws')
        expected = {registry: [{'type': 'insecureAcceptAnything'}] for registry in unsigned}
        for registry in ('registry.redhat.io', 'registry.access.redhat.com'):
            expected[registry] = [{'type': 'signedBy', 'keyType': 'GPGKeys',
                                   'keyPath': '/etc/pki/rpm-gpg/RPM-GPG-KEY-redhat-release'}]
        self.assertEqual(policy['transports']['docker'], expected)
        for transport in ('docker-archive', 'oci-archive', 'dir', 'oci', 'containers-storage'):
            self.assertIn(transport, policy['transports'])

    def test_launchd_jobs_start_a_system_program(self):
        """macOS posts "Background Items Added" for a new job and again whenever the program it starts gets a new code
        signature: an upgraded unsigned or ad hoc signed binary or script (brew, sketchybar, borders, our scripts) would
        alert after every update. Apple's own /bin and /usr programs keep theirs, so each job starts one of them."""
        templates = sorted(ROOT.glob('roles/*/templates/*.plist.j2'))
        self.assertGreater(len(templates), 5)
        for template in templates:
            text = template.read_text()
            program = re.search(r'<key>Program</key>\s*<string>([^<]*)</string>', text)
            comment = r'(?:\s*<!--.*?-->)?'
            first = program or re.search(rf'<key>ProgramArguments</key>{comment}\s*<array>{comment}\s*<string>([^<]*)</string>',
                                         text, re.S)
            self.assertIsNotNone(first, template)
            self.assertRegex(first.group(1), r'^/(bin|sbin|usr/bin|usr/sbin|usr/libexec)/[a-z-]+$', template)

    def test_containers_conf_finds_virtiofsd(self):
        """podman machine (QEMU) needs virtiofsd, which Fedora installs as /usr/libexec/virtiofsd: outside podman's
        helper directories and PATH. The list is appended to, so podman's own directories stay first."""
        conf = tomllib.loads(self.read('containers_conf'))
        self.assertEqual(conf['engine']['helper_binaries_dir'], ['/usr/libexec', {'append': True}])

    def test_usbguard_rules_have_no_name_globs(self):
        rules = [l for l in self.read('usbguard').splitlines() if l and not l.startswith('#')]
        self.assertTrue(any(l.startswith('allow id 1050:*') for l in rules))
        for rule in rules:
            self.assertNotRegex(rule, r'\bname\b[^\n]*\*', rule)

    def test_gitconfig_round_trips_printable_names(self):
        name = subprocess.check_output(['git', 'config', '--file', self.out / 'gitconfig_name', '--get', 'user.name'],
                                       text=True)
        self.assertEqual(name.rstrip('\n'), CASES['gitconfig_name'][1]['dotfiles_user_name'])

    def test_gitconfig_aliases_sign_off(self):
        text = self.read('gitconfig')
        alias = text.split('[alias]')[1].split('\n[')[0]
        self.assertRegex(alias, r'(?m)^\s*fixup = commit -s --fixup$')
        self.assertRegex(alias, r"(?m)^\s*wip = commit -s -m 'WIP: snapshot'$")

    def test_gitconfig_https_for_own_repos_ssh_for_upstream_and_pushsk(self):
        user = re.search(r'insteadOf = git@github.com:([^/]+)/', self.read('gitconfig')).group(1)
        with tempfile.TemporaryDirectory() as name:
            log = Path(name) / 'ssh-log'
            fake_ssh = Path(name) / 'fake-ssh'
            fake_ssh.write_text(f'#!/bin/sh\n[ "$1" = -G ] && exit 0\necho "$@" >> {log}\nexit 1\n')
            fake_ssh.chmod(0o755)
            env = dict(os.environ, GIT_CONFIG_GLOBAL=str(self.out / 'gitconfig'), GIT_CONFIG_NOSYSTEM='1', HOME=name,
                       GIT_SSH_COMMAND=f'sh {fake_ssh}', GIT_TERMINAL_PROMPT='0')
            repo = Path(name) / 'r'
            (Path(name) / '.config/git').mkdir(parents=True)
            shutil.copy(ROOT / 'roles/dotfiles/files/git-pushsk', Path(name) / '.config/git/pushsk')

            def git(*args, check=True):
                return subprocess.run(['git', '-C', str(repo), *args], env=env, capture_output=True, text=True,
                                      check=check).stdout.strip()
            subprocess.run(['git', 'init', '-q', str(repo)], check=True, env=env)
            git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '--allow-empty', '-m', 'x')
            own = f'https://github.com/{user}/r.git'
            for remote, url, fetch, push in [
                    ('a', own, own, own), ('b', f'git@github.com:{user}/r.git', own, own),
                    ('c', f'ssh://git@github.com/{user}/r.git', own, own),
                    ('d', 'https://github.com/up/r.git', 'https://github.com/up/r.git', 'ssh://git@github.com/up/r.git')]:
                git('remote', 'add', remote, url)
                self.assertEqual(git('remote', 'get-url', remote), fetch, url)
                self.assertEqual(git('remote', 'get-url', '--push', remote), push, url)
                git('pushsk', remote, check=False)
                self.assertIn(f'{"up" if remote == "d" else user}/r.git', log.read_text().splitlines()[-1])
                self.assertIn('-p 22', log.read_text().splitlines()[-1])  # the explicit-port SSH URL
            # pushsk follows the push URL (fetch from upstream, push to the fork) and refuses -u.
            git('remote', 'add', 'e', 'https://github.com/up/r.git')
            git('remote', 'set-url', '--push', 'e', f'git@github.com:{user}/fork.git')
            git('pushsk', 'e', 'HEAD', check=False)
            self.assertIn(f'{user}/fork.git', log.read_text().splitlines()[-1])
            refused = subprocess.run(['git', '-C', str(repo), 'pushsk', 'e', '-u', 'HEAD'], env=env, capture_output=True,
                                     text=True, check=False)
            self.assertEqual(refused.returncode, 2, refused.stderr)
            for args in [['e', '-fu', 'HEAD'], ['e', '--set-up', 'HEAD'], ['e', '--force-with-lease', 'HEAD'],
                         ['e', '--force-with-lease=main', 'HEAD'], ['-f', 'e', 'HEAD']]:
                refused = subprocess.run(['git', '-C', str(repo), 'pushsk', *args], env=env, capture_output=True,
                                         text=True, check=False)
                self.assertEqual(refused.returncode, 2, (args, refused.stderr))
            lines = len(log.read_text().splitlines())
            git('pushsk', 'e', f'--force-with-lease=main:{"0" * 40}', 'HEAD', check=False)
            self.assertEqual(len(log.read_text().splitlines()), lines + 1)  # an explicit lease reaches ssh

    def test_global_pre_push_refuses_https_pushes_outside_own_github_user(self):
        user = re.search(r'insteadOf = git@github.com:([^/]+)/', self.read('gitconfig')).group(1)
        hook = ROOT / 'roles/dotfiles/files/git-template-pre-push'
        with tempfile.TemporaryDirectory() as name:
            env = dict(os.environ, GIT_CONFIG_GLOBAL=str(self.out / 'gitconfig'), GIT_CONFIG_NOSYSTEM='1', HOME=name)
            subprocess.run(['git', 'init', '-q', name], check=True, env=env)
            self.assertEqual(subprocess.run(['git', '-C', name, 'config', 'github.user'], env=env, capture_output=True,
                                            text=True, check=True).stdout.strip(), user)

            def push(url, global_config=str(self.out / 'gitconfig')):
                return subprocess.run(['sh', str(hook), 'origin', url], cwd=name, input='',
                                      env=dict(env, GIT_CONFIG_GLOBAL=global_config), capture_output=True,
                                      text=True, check=False).returncode
            for url in [f'https://github.com/{user}/r.git', f'https://github.com/{user.upper()}/r',
                        f'https://x-access-token:t@github.com/{user}/r.git', f'https://github.com/{user}/r.git/',
                        f'ssh://git@github.com/up/r.git',
                        'git@github.com:up/r.git', 'https://gitlab.com/up/r.git', '/srv/r.git']:
                self.assertEqual(push(url), 0, url)
            for url in ['https://github.com/up/r.git', 'HTTPS://GitHub.com/up/r', 'https://github.com:443/up/r.git',
                        'https://www.github.com/up/r', 'https://tok@github.com/up/r.git', 'http://github.com/up/r',
                        'https://github.com./up/r', 'https://github.com//up/r.git',
                        f'https://github.com/{user}x/r.git', f'https://github.com/x{user}/r.git',
                        f'https://github.com/{user}/../up/r', f'https://github.com/{user}/%2e%2e/up/r',
                        f'https://github.com/{user}/r/../../up/r', f'https://github.com/{user}//up/r',
                        f'https://github.com/{user}/..', f'https://github.com/{user}/r%2fx',
                        'https://github%2ecom/up/r', f'https://github%2Ecom/{user}/r', 'https://%67ithub.com/up/r',
                        'https::https://github.com/up/r']:
                self.assertEqual(push(url), 1, url)
            self.assertEqual(push(f'https://github.com/{user}/r.git', os.devnull), 1)  # no github.user: refuse

    def test_global_pre_push_holds_a_developer_agent_to_its_claims_branch(self):
        hook = ROOT / 'roles/dotfiles/files/git-template-pre-push'
        with tempfile.TemporaryDirectory() as name:
            env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1', HOME=name)
            subprocess.run(['git', 'init', '-q', name], check=True, env=env)

            def push(ref, session='claude-personal-proj-fix-0123456789'):
                line = f'{ref} {"1" * 40} {ref} {"0" * 40}\n'
                return subprocess.run(['sh', str(hook), 'origin', '/srv/r.git'], cwd=name, input=line, text=True,
                                      env=dict(env, AGENT_START_SESSION=session), capture_output=True,
                                      check=False).returncode
            for ref in ('refs/heads/fix/issue-0123456789', 'refs/heads/fix/issue-0123456789-2'):
                self.assertEqual(push(ref), 0, ref)
            for ref in ('refs/heads/main', 'refs/heads/fix/issue-9999999999', 'refs/heads/topic', 'refs/tags/v1'):
                self.assertEqual(push(ref), 1, ref)
            for session in ('', 'claude-personal-proj-t1', 'claude-personal-proj-fix-typos'):
                self.assertEqual(push('refs/heads/main', session), 0, session)

    def test_credential_helper_gives_the_token_only_to_own_and_allowlisted_repos(self):
        user = re.search(r'insteadOf = git@github.com:([^/]+)/', self.read('gitconfig')).group(1)
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            (home / '.config/git').mkdir(parents=True)
            shutil.copy(ROOT / 'roles/dotfiles/files/git-gh-credential', home / '.config/git/gh-credential')
            (home / '.config/git/github-https-read').write_text('priv/readme\n-bad/repo\n')
            self.assertIn('grep -Fqx -e "$_path"', (ROOT / 'roles/dotfiles/files/git-gh-credential').read_text())
            (home / 'bin').mkdir()
            (home / 'bin/gh').write_text('#!/bin/sh\ncat >/dev/null\nprintf "username=x\\npassword=TOKEN\\n"\n')
            (home / 'bin/gh').chmod(0o755)
            # macOS names gh by its Homebrew path, which would reach the host's real gh: the stub stands in for it
            helper = re.compile(r'^(\thelper = !sh ~/\.config/git/gh-credential) (\S+)$', re.M)
            self.assertRegex(helper.search(self.read('gitconfig')).group(2), r'^(gh|/.+/bin/gh)$')
            gitconfig = home / 'gitconfig'
            gitconfig.write_text(helper.sub(lambda m: f"{m.group(1)} {home / 'bin/gh'}", self.read('gitconfig')))
            env = dict(os.environ, GIT_CONFIG_GLOBAL=str(gitconfig), GIT_CONFIG_NOSYSTEM='1',
                       HOME=name, XDG_CONFIG_HOME=str(home / '.config'), GIT_TERMINAL_PROMPT='0',
                       GIT_ASKPASS='', SSH_ASKPASS='', PATH=f"{home / 'bin'}:{os.environ['PATH']}")
            env.pop('GIT_ASKPASS'); env.pop('SSH_ASKPASS')

            def token(url):
                result = subprocess.run(['git', 'credential', 'fill'], input=f'url={url}\n\n', cwd=name, env=env,
                                        capture_output=True, text=True, check=False)
                return 'password=TOKEN' in result.stdout
            for url in [f'https://github.com/{user}/r.git', f'https://github.com/{user.upper()}/r',
                        f'https://github.com/{user}/r/', 'https://github.com/priv/readme.git']:
                self.assertTrue(token(url), url)
            for url in ['https://github.com/up/r.git', f'https://github.com/{user}x/r', f'https://github.com/{user}/../up/r',
                        f'https://github.com/{user}/%2e%2e/up/r', f'https://github.com/{user}/r/../../up/r',
                        f'https://github.com/{user}//up/r', 'https://github.com/priv/other', f'https://github.com/{user}',
                        'https://github%2ecom/up/r', 'https://github.com/up/r:x', f'https://github.com/{user}/..',
                        'https://GitHub.com/up/r',
                        'https://github.com/-v/r', 'https://github.com/-e/priv', 'https://github.com/-bad/repo',
                        'https://github.com/-f/dev']:
                self.assertFalse(token(url), url)
            for bad_path in ('-v/r', '-e/priv', '-bad/repo', '-f/dev/null'):
                res = subprocess.run(
                    ['sh', str(home / '.config/git/gh-credential'), str(home / 'bin/gh'), 'get'],
                    input=f'protocol=https\nhost=github.com\npath={bad_path}\n\n',
                    cwd=name, env=env, capture_output=True, text=True, check=False)
                self.assertEqual(res.returncode, 0, (bad_path, res.stderr))
                self.assertEqual(res.stdout, '', bad_path)
                self.assertEqual(res.stderr, '', bad_path)
            # A repo-local github.user cannot widen the owner.
            subprocess.run(['git', 'init', '-q', name + '/repo'], check=True, env=env)
            subprocess.run(['git', '-C', name + '/repo', 'config', 'github.user', 'up'], check=True, env=env)
            self.assertFalse(subprocess.run(['git', 'credential', 'fill'], input='url=https://github.com/up/r\n\n',
                                            cwd=name + '/repo', env=env, capture_output=True, text=True,
                                            check=False).stdout.count('TOKEN'))

    def test_global_hooks_chain_to_repo_hooks_only_when_opted_in(self):
        with tempfile.TemporaryDirectory() as name:
            home, repo = Path(name), Path(name) / 'repo'
            hooks = home / 'hooks'
            hooks.mkdir()
            for hook in ('prepare-commit-msg', 'commit-msg'):
                shutil.copy(ROOT / f'roles/dotfiles/files/git-template-{hook}', hooks / hook)
                (hooks / hook).chmod(0o755)
            (home / 'gitconfig').write_text(f'[core]\n\thooksPath = {hooks}\n[user]\n\tname = t\n\temail = t@t\n')
            env = dict(os.environ, GIT_CONFIG_GLOBAL=str(home / 'gitconfig'), GIT_CONFIG_NOSYSTEM='1', HOME=name)
            subprocess.run(['git', 'init', '-q', str(repo)], check=True, env=env)
            (repo / '.githooks').mkdir()
            marker = home / 'ran'
            (repo / '.githooks/prepare-commit-msg').write_text(f'#!/bin/sh\necho x >> {marker}\n')
            (repo / '.githooks/prepare-commit-msg').chmod(0o755)

            def commit(setting):
                if setting is None:
                    subprocess.run(['git', '-C', str(repo), 'config', '--unset', 'laptop.repoHooks'], env=env)
                else:
                    subprocess.run(['git', '-C', str(repo), 'config', 'laptop.repoHooks', setting], check=True, env=env)
                subprocess.run(['git', '-C', str(repo), 'commit', '-q', '-s', '--allow-empty', '-m', 'Test: x'],
                               check=True, env=env)
                return marker.read_text().count('x') if marker.exists() else 0
            self.assertEqual(commit(None), 0)  # not opted in: the repo's hooks do not run
            self.assertEqual(commit('.githooks'), 1)
            self.assertEqual(commit('../repo/.githooks'), 1)  # a path out of the repo is ignored
            self.assertEqual(commit('/tmp'), 1)

    def test_commit_msg_skips_sign_off_only_in_temp_repos(self):
        hook = ROOT / 'roles/dotfiles/files/git-template-commit-msg'
        with tempfile.TemporaryDirectory(dir='/tmp') as name:
            env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', HOME=name)
            message = Path(name) / 'msg'
            message.write_text('Test: no sign-off\n')

            def check(repo):
                subprocess.run(['git', 'init', '-q', str(repo)], check=True, env=env)
                return subprocess.run(['bash', str(hook), str(message)], cwd=repo, env=env, capture_output=True,
                                      text=True, check=False).returncode
            self.assertEqual(check(Path(name) / 'scratch'), 0)  # under /tmp: a test suite's throwaway repo
            clone = Path(name) / 'worktree'
            subprocess.run(['git', 'init', '-q', str(clone)], check=True, env=env)
            subprocess.run(['git', '-C', str(clone), 'remote', 'add', 'origin', 'https://example.test/r.git'], check=True,
                           env=env)
            self.assertEqual(subprocess.run(['bash', str(hook), str(message)], cwd=clone, env=env, capture_output=True,
                                            check=False).returncode, 1)  # under /tmp but a real clone: rule applies
            with tempfile.TemporaryDirectory(dir=non_temp_dir()) as real:
                self.assertEqual(check(Path(real) / 'work'), 1)  # a real repository still needs Signed-off-by
                # the agents' TMPDIR (~/tmp/t) is temp; the rest of ~/tmp holds real clones
                home_env = dict(env, HOME=real)
                for repo, expected in [(Path(real) / 'tmp/t/scratch', 0), (Path(real) / 'tmp/clone', 1),
                                       (Path(real) / 'tmp/tt/clone', 1)]:
                    subprocess.run(['git', 'init', '-q', str(repo)], check=True, env=home_env)
                    self.assertEqual(subprocess.run(['bash', str(hook), str(message)], cwd=repo, env=home_env,
                                                    capture_output=True, check=False).returncode, expected, str(repo))

    def test_global_hooks_do_not_loop_with_a_repo_that_calls_them(self):
        """A repo with its own core.hooksPath whose hooks call the global hooks (Health) runs each hook once: relative and
        absolute hooksPath forms, a commit and a real push, and a bare repository's push."""
        hooks_names = ('pre-commit', 'prepare-commit-msg', 'commit-msg', 'pre-push')
        with tempfile.TemporaryDirectory(dir=non_temp_dir()) as name:
            home = Path(name)
            hooks = home / 'global'
            hooks.mkdir()
            for hook in hooks_names:
                shutil.copy(ROOT / f'roles/dotfiles/files/git-template-{hook}', hooks / hook)
                (hooks / hook).chmod(0o755)
            (home / 'gitconfig').write_text(f'[core]\n\thooksPath = {hooks}\n[user]\n\tname = t\n\temail = t@t\n')
            env = dict(os.environ, GIT_CONFIG_GLOBAL=str(home / 'gitconfig'), GIT_CONFIG_NOSYSTEM='1', HOME=name,
                       PATH=f"/nonexistent:{os.environ['PATH']}")
            env.pop('TMPDIR', None)

            def git(*args, cwd=None):
                return subprocess.run(['git', *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=60,
                                      check=False)

            def repo_hooks(directory, log):
                """Hooks that log, then call the global hook; capped at 5 runs, so a regression ends instead of looping."""
                directory.mkdir(parents=True, exist_ok=True)
                for hook in hooks_names:
                    own = directory / hook
                    own.write_text(f'#!/bin/sh\necho {hook} >> {log}\n'
                                   f'[ "$(grep -c . {log})" -lt 5 ] || exit 0\nexec "{hooks}/{hook}" "$@"\n')
                    own.chmod(0o755)

            git('init', '-q', '--bare', str(home / 'remote.git'))
            for form in ('relative', 'absolute'):
                repo, log = home / form, home / f'{form}.log'
                git('init', '-q', str(repo))
                path = '.git/hooks' if form == 'relative' else str(repo / '.git/hooks')
                git('-C', str(repo), 'config', 'core.hooksPath', path)
                repo_hooks(repo / '.git/hooks', log)
                committed = git('-C', str(repo), 'commit', '-q', '-s', '--allow-empty', '-m', 'Test: x')
                self.assertEqual(committed.returncode, 0, committed.stderr)
                pushed = git('-C', str(repo), 'push', '-q', str(home / 'remote.git'), f'HEAD:{form}')
                self.assertEqual(pushed.returncode, 0, pushed.stderr)
                self.assertEqual(sorted(log.read_text().split()), sorted(hooks_names), form)
            # A bare repository with a relative hooksPath: git resolves it against the git directory.
            bare, log = home / 'bare.git', home / 'bare.log'
            git('clone', '-q', '--bare', str(home / 'relative'), str(bare))
            git('-C', str(bare), 'config', 'core.hooksPath', 'hooks')
            repo_hooks(bare / 'hooks', log)
            pushed = git('-C', str(bare), 'push', '-q', str(home / 'remote.git'), 'HEAD:bare')
            self.assertEqual(pushed.returncode, 0, pushed.stderr)
            self.assertEqual(log.read_text().split(), ['pre-push'])

    def test_laptop_setup_clone_runs_its_commit_msg_rules_through_the_global_hooks(self):
        """Agent worktrees come from the role's clone of this repo, which has no core.hooksPath (make hooks was never run
        there): only the repos.yml opt-in makes the global hook run .githooks/commit-msg, so a subject CI refuses is
        refused at commit time."""
        repos = yaml.safe_load((ROOT / 'group_vars/all/repos.yml').read_text())['git_repos_public']
        (entry,) = [repo for repo in repos if repo['url'].endswith('/laptop-setup')]
        self.assertTrue(entry.get('hooks'))
        with tempfile.TemporaryDirectory() as name:
            home, repo = Path(name), Path(name) / 'repo'
            (home / 'hooks').mkdir()
            shutil.copy(ROOT / 'roles/dotfiles/files/git-template-commit-msg', home / 'hooks/commit-msg')
            (home / 'hooks/commit-msg').chmod(0o755)
            (home / 'gitconfig').write_text(f'[core]\n\thooksPath = {home / "hooks"}\n[user]\n\tname = t\n\temail = t@t\n')
            env = dict(os.environ, GIT_CONFIG_GLOBAL=str(home / 'gitconfig'), GIT_CONFIG_NOSYSTEM='1', HOME=name)
            subprocess.run(['git', 'init', '-q', str(repo)], check=True, env=env)
            shutil.copytree(ROOT / '.githooks', repo / '.githooks')
            (repo / 'scripts').mkdir()
            shutil.copy(ROOT / 'scripts/gpg-policy.sh', repo / 'scripts/gpg-policy.sh')
            subprocess.run(['git', '-C', str(repo), 'config', 'laptop.repoHooks', '.githooks'], check=True, env=env)

            def commit(subject):
                return subprocess.run(['git', '-C', str(repo), 'commit', '-q', '-s', '--allow-empty', '-m', subject],
                                      env=env, capture_output=True, text=True, check=False)
            refused = commit('Docs: Added a line')
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn('past-tense', refused.stderr)
            self.assertEqual(commit('Docs: line').returncode, 0)

    def test_fork_remotes_use_https_so_agents_can_push(self):
        repos = yaml.safe_load((ROOT / 'group_vars/all/repos.yml').read_text())
        remotes = [remote['url'] for repo in repos['git_repos_public'] for remote in repo.get('extra_remotes', [])]
        self.assertTrue(remotes)
        prefix = 'https://github.com/{{ dotfiles_github_user }}/'  # a fork is the owner's, over HTTPS
        self.assertEqual([url for url in remotes if not url.startswith(prefix)], [])

    def test_gitconfig_merge_and_diff_tool_per_os(self):
        for name, tool in [('gitconfig_linux', 'meld'), ('gitconfig_darwin', 'vimdiff')]:
            for key in ('merge.tool', 'diff.tool'):
                with self.subTest(name=name, key=key):
                    value = subprocess.run(['git', 'config', '--file', str(self.out / name), '--get', key],
                                           capture_output=True, text=True).stdout.strip()
                    self.assertEqual(value, tool)

    def test_wm_configs_have_no_trailing_comments_after_commands(self):
        for name in ('sway', 'i3'):
            for number, line in enumerate(self.read(name).splitlines(), 1):
                stripped = line.strip()
                if stripped.startswith(('exec', 'bindsym', 'bindcode', 'output', 'input')):
                    # sway/i3 pass a trailing '#...' to the command (exec) or reject it
                    self.assertNotRegex(line, r'\s#\s', f'{name}:{number}: {line}')

    def test_i3status_uses_the_exact_mounted_disk_paths(self):
        config = self.read('i3status_disks')
        paths = ['/mnt/My Disk', '/mnt/MyDisk', '/mnt/Données', r'/mnt/A\"B\\C']
        self.assertEqual(re.findall(r'^order \+= "disk (.*)"$', config, re.M), paths)
        self.assertEqual(re.findall(r'^disk "(.*)" \{', config, re.M), paths)
        for path in paths:
            self.assertIn(f'format = "{path} %avail/%total"', config)

    def test_i3status_order_entries_on_separate_lines(self):
        lines = self.read('i3status').splitlines()
        order = [l for l in lines if l.startswith('order')]
        self.assertGreaterEqual(len(order), 7)
        for line in order:
            self.assertRegex(line, r'^order \+= "[^"]+"$')

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_counts_rootless_containers_and_agents_by_provider(self):
        daemons = ('pts/6    claude claude remote-control --name h-claude-personal\\n'
                   'pts/7    codex /opt/bin/codex remote-control --no-daemon\\n'
                   '?        agy /opt/bin/agy remote-control serve\\n')
        cases = [
            # pts/0 and pts/3: a second agent process on a terminal is the same session; terminal-less codex and agy
            # helpers are not sessions; the remote-control daemons (pts/6, pts/7, agy's, which has no terminal) are
            # running agents and count, each under its provider
            ('pts/0    claude claude --name a\\n?        codex codex app-server\\n?        codex codex x\\n'
             'pts/3    codex codex\\n?        agy agy helper\\npts/4    node node x\\npts/5    zsh -zsh\\n'
             'pts/3    codex codex\\npts/0    agy agy\\npts/8    claude claude --continue -n agentd --remote-control\\n'
             + daemons, 'Claude 3 Codex 2 Gemini 1'),
            # only the manager: a provider with no agent is left out
            ('pts/8    claude claude --continue -n agentd --remote-control\\n', 'Claude 1'),
            ('pts/5    zsh -zsh\\n?        codex codex app-server\\n', 'AI 0'),
        ]
        for ps_output, expected in cases:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as name:
                stubs = Path(name)
                def stub(command, body):
                    (stubs / command).write_text('#!/bin/sh\n' + body + '\n')
                    (stubs / command).chmod(0o755)
                stub('i3status', 'printf \'{"version":1}\\n[\\n[{"name":"wireless","full_text":"WIFI"}]\\n\'')
                stub('podman', 'printf "a1\\nb2\\n"')
                stub('ps', 'printf "%s"' % ps_output.replace('%', '%%'))
                for quiet in ['nmcli', 'tailscale', 'rpm', 'virsh']:
                    stub(quiet, 'exit 1')
                script = stubs / 'bar-status'
                script.write_text(self.read('bar_status'))
                result = subprocess.run(['bash', str(script)], capture_output=True, text=True, timeout=30,
                                        env=dict(os.environ, PATH=f'{stubs}:/usr/bin:/bin', HOME=name))
                update = result.stdout.splitlines()[-1]
                self.assertIn('"full_text":"CTR 2"', update)
                self.assertIn('"full_text":"%s"' % expected, update)

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_hides_ctr_and_vm_at_zero(self):
        """Like VM, CTR shows only with a running container: podman answering with none leaves no CTR field."""
        update = self.run_linux_bar({'podman': 'exit 0', 'virsh': 'exit 0'})
        self.assertNotIn('"name":"containers"', update)
        self.assertNotIn('"name":"vms"', update)
        self.assertIn('"full_text":"CTR 1"', self.run_linux_bar({'podman': 'printf "c1\\n"'}))

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_i3status_disks_show_free_out_of_total_with_the_unit_once_when_it_is_shared(self):
        self.assertRegex(self.read('i3status'), r'disk "/" \{\s+format = "/ %avail/%total"')
        with tempfile.TemporaryDirectory() as name:
            stubs = Path(name)
            def stub(command, body):
                (stubs / command).write_text('#!/bin/sh\n' + body + '\n')
                (stubs / command).chmod(0o755)
            stub('i3status', 'printf \'{"version":1}\\n[\\n[{"name":"disk_info","full_text":"/ 120.5 GiB/476.9 GiB"},'
                             '{"name":"disk_info","full_text":"/tmp 3.1 GiB/1.1 TiB"},'
                             '{"name":"disk_info","full_text":"/data 812.0 MiB/952.3 GiB"},'
                             '{"name":"disk_info","full_text":"/full 640 KiB/1.0 GiB"}]\\n\'')
            for quiet in ['nmcli', 'tailscale', 'rpm', 'virsh', 'podman', 'ps', 'wpctl']:
                stub(quiet, 'exit 1')
            script = stubs / 'bar-status'
            script.write_text(self.read('bar_status'))
            result = subprocess.run(['bash', str(script)], capture_output=True, text=True, timeout=30,
                                    env=dict(os.environ, PATH=f'{stubs}:/usr/bin:/bin', HOME=name))
            update = re.sub(' +', ' ', result.stdout.splitlines()[-1])  # without the held padding
            # one unit after the total when both sides share it (as RAM does); both kept when they differ
            self.assertIn('"full_text":"/ 120.5/476.9G"', update)
            self.assertIn('"full_text":"/tmp 3.1G/1.1T"', update)
            self.assertIn('"full_text":"/data 812.0M/952.3G"', update)
            self.assertIn('"full_text":"/full 640K/1.0G"', update)  # a nearly full disk

    def run_linux_bar(self, stubs, name='bar_status', timeout=30, sockets=('virtqemud-sock',), system_active=True,
                      qemu=True, updates=1):
        """Run the rendered sway/i3 bar wrapper once with stub commands first on PATH; returns its last update line.
        sockets: libvirt sockets that exist in the stub XDG_RUNTIME_DIR; system_active: what the systemctl stub says of
        virtqemud/libvirtd; qemu: whether the pgrep stub finds a qemu process; updates: how many updates the i3status
        stub emits (the last line returned is the last update). Every virsh call is logged ("AUTOSTART args") and left in
        self.virsh_calls, every systemctl call about virtqemud in self.systemctl_calls."""
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp, 'run')
            (run / 'libvirt').mkdir(parents=True)
            servers = []
            for sock in sockets:
                server = socket.socket(socket.AF_UNIX)
                server.bind(str(run / 'libvirt' / sock))
                servers.append(server)
            logged = {}
            if 'virsh' in stubs:  # the stub's own body runs after the call is logged
                logged['virsh'] = 'echo "${LIBVIRT_AUTOSTART-unset} $*" >> "$(dirname "$0")/virsh.calls"\n' + stubs['virsh']
            try:
                for command, body in {'i3status': 'printf \'{"version":1}\\n[\\n[{"name":"wireless","full_text":"WIFI"}]\\n\''
                                                  + ''.join(' ; printf \',[{"name":"wireless","full_text":"WIFI"}]\\n\'' for _ in range(updates - 1)),
                                      'podman': 'exit 1', 'ps': 'exit 1', 'nmcli': 'exit 1', 'tailscale': 'exit 1',
                                      'rpm': 'exit 1', 'pgrep': 'exit ' + ('0' if qemu else '1'),
                                      'systemctl': 'echo "$*" >> "$(dirname "$0")/systemctl.calls"\n'
                                                   'case "$*" in "is-active --quiet virtqemud.service libvirtd.service") exit '
                                                   + ('0' if system_active else '3') + ';; *) exit 3;; esac',
                                      **{**stubs, **logged}}.items():
                    (Path(tmp) / command).write_text('#!/bin/sh\n' + body + '\n')
                    (Path(tmp) / command).chmod(0o755)
                script = Path(tmp) / 'bar-status'
                script.write_text(self.read(name))
                result = subprocess.run(['bash', str(script)], capture_output=True, text=True, timeout=timeout,
                                        env=dict(os.environ, PATH=f'{tmp}:/usr/bin:/bin', HOME=tmp, XDG_RUNTIME_DIR=str(run),
                                                 LIBVIRT_DEFAULT_URI='x:///y'))
            finally:
                for server in servers:
                    server.close()
            calls = Path(tmp, 'virsh.calls')
            self.virsh_calls = calls.read_text().splitlines() if calls.exists() else []
            calls = Path(tmp, 'systemctl.calls')
            self.systemctl_calls = [c for c in calls.read_text().splitlines() if 'virtqemud' in c] if calls.exists() else []
            return result.stdout.splitlines()[-1]

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_counts_running_libvirt_guests_without_starting_anything(self):
        """VM N from virsh, observing only: the session URI is asked only when its socket exists (LIBVIRT_AUTOSTART=0), the
        system one only while systemctl says virtqemud/libvirtd is active; each guest of each URI counts (separate
        daemons); a failing virsh counts nothing, a hung one or systemctl shows no count (the last one stays); desktop_status_vm: false asks nothing."""
        by_uri = lambda session, system: ('case "$*" in "-r -c qemu:///session list --state-running --name") ' + session +
                                          ';; "-r -c qemu:///system list --state-running --name") ' + system +
                                          ';; *) exit 2;; esac')
        field = '"full_text":"VM '
        session, system = '-r -c qemu:///session list --state-running --name', '-r -c qemu:///system list --state-running --name'
        self.assertNotIn(field, self.run_linux_bar({'virsh': by_uri('printf "\\n"', 'printf "\\n"')}))  # zero
        self.assertIn(field + '1"', self.run_linux_bar({'virsh': by_uri('printf "a\\n\\n"', 'exit 1')}))
        self.assertIn(field + '1"', self.run_linux_bar({'virsh': by_uri('exit 1', 'printf "web server\\n\\n"')}))
        if not shutil.which('virsh', path='/usr/bin:/bin'):  # never run a real one
            self.assertNotIn(field, self.run_linux_bar({}))  # no virsh on PATH at all
        # both present: counted, each call read-only and with autostart off
        update = self.run_linux_bar({'virsh': by_uri('printf "a\\nb\\n\\n"', 'printf "c\\n\\n"')})
        self.assertIn(field + '3"', update)
        self.assertCountEqual(self.virsh_calls, [f'0 {session}', f'0 {system}'])
        # a guest of the same name in each URI is two guests
        self.assertIn(field + '3"', self.run_linux_bar({'virsh': by_uri('printf "a\\nb\\n"', 'printf "b\\n"')}))
        # the other socket name counts as well
        self.assertIn(field + '1"', self.run_linux_bar({'virsh': by_uri('printf "a\\n"', 'exit 1')}, sockets=('libvirt-sock',)))
        # no session socket: the session URI is never asked (that would start the user's daemon)
        update = self.run_linux_bar({'virsh': by_uri('printf "a\\n"', 'printf "c\\n"')}, sockets=())
        self.assertIn(field + '1"', update)
        self.assertEqual(self.virsh_calls, [f'0 {system}'])
        # systemd says the system daemon is not active: the system URI is never asked (that would socket-activate it)
        update = self.run_linux_bar({'virsh': by_uri('printf "a\\n"', 'printf "c\\n"')}, system_active=False)
        self.assertIn(field + '1"', update)
        self.assertEqual(self.virsh_calls, [f'0 {session}'])
        # neither: no call at all, no field
        self.assertNotIn(field, self.run_linux_bar({'virsh': 'printf "a\\n"'}, sockets=(), system_active=False))
        self.assertEqual(self.virsh_calls, [])
        # no qemu process: nothing is asked (even a read-only client keeps an idle daemon alive), no field
        self.assertNotIn(field, self.run_linux_bar({'virsh': 'printf "a\\n"'}, qemu=False))
        self.assertEqual((self.virsh_calls, self.systemctl_calls), ([], []))
        # a qemu process: the daemons are asked
        self.run_linux_bar({'virsh': 'printf "a\\n"'})
        self.assertEqual(self.systemctl_calls, ['is-active --quiet virtqemud.service libvirtd.service'])
        # two updates in a row (the count is refreshed every 30 s): the second still shows it
        update = self.run_linux_bar({'virsh': 'printf "a\\n"'}, updates=2)
        self.assertEqual(len(self.virsh_calls), 2)  # one refresh, one URI each of the two
        self.assertIn(field + '2"', update)
        self.assertEqual(update[:1], ',')
        # virsh gone by the second update (a refresh is not due): no stale count
        if not shutil.which('virsh', path='/usr/bin:/bin'):
            update = self.run_linux_bar({'virsh': 'rm -f "$0"; printf "a\\n"'}, updates=2, sockets=())
            self.assertNotIn(field, update)
        # no terminal is read
        update = self.run_linux_bar({'virsh': '[ -t 0 ] && exit 4; printf "a\\n"'})
        self.assertIn(field + '2"', update)
        # a failure that still printed names counts nothing
        self.assertNotIn(field, self.run_linux_bar({'virsh': 'printf "a\\nb\\n"; exit 1'}))
        # a hang (one that ignores TERM too) is cut off at 2 s and says nothing about the guests: no partial count, no zero
        hang = 'exec perl -e \'$SIG{TERM} = "IGNORE"; sleep 30\''
        start = time.monotonic()
        update = self.run_linux_bar({'virsh': by_uri(hang, 'printf "a\\n"')})
        self.assertLess(time.monotonic() - start, 10)
        self.assertNotIn(field, update)
        self.assertNotIn(field, self.run_linux_bar({'virsh': by_uri('printf "a\\n"', hang)}))
        self.assertNotIn(field, self.run_linux_bar({'virsh': hang}))
        # systemctl that hangs: the system URI is not asked and the count is not guessed from the session one alone
        self.assertNotIn(field, self.run_linux_bar({'virsh': 'printf "a\\n"', 'systemctl': 'sleep 30'}))
        # the toggle off asks nothing
        update = self.run_linux_bar({'virsh': by_uri('printf "a\\n"', 'printf "b\\n"')}, name='bar_status_vm_off')
        self.assertNotIn(field, update)
        self.assertEqual(self.virsh_calls, [])
        # it sits beside CTR, before AI
        update = self.run_linux_bar({'virsh': 'printf "a\\n"', 'podman': 'printf "c1\\n"'})
        self.assertRegex(update, r'"full_text":"CTR 1".*"full_text":"VM 2".*"full_text":"AI 0".*"name":"wireless"')

    def test_mac_bar_amounts_are_at_most_four_characters(self):
        amount = re.search(r'^amount\(\) \{.*?^\}$', self.read('sketchybar_status'), re.M | re.S).group(0)
        cases = {0: '0.0M', 300 * 2**10: '0.2M', 54 * 2**20: '54M', 999 * 2**20: '999M', 1000 * 2**20: '0.9G',
                 1023 * 2**20: '0.9G', 2**30: '1.0G', 123 * 2**30: '123G', 999 * 2**30: '999G', 1000 * 2**30: '0.9T'}
        script = amount + ''.join(f'\namount x {b}; printf "%s|" "$x"' for b in cases)
        result = subprocess.run([SKETCHYBAR_BASH, '-c', script], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stdout.split('|')[:-1], list(cases.values()), result.stderr)
        self.assertTrue(all(len(v) <= 4 for v in cases.values()))

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_drops_ctr_when_podman_goes_away_and_keeps_the_outputs_when_a_query_fails(self):
        wifi = '[{"name":"wireless","full_text":"W"}]'
        with tempfile.TemporaryDirectory() as name:
            # podman answers once and removes itself: the next look (30 s on) finds no podman, so no stale count
            arrays, result = self.run_bar(self.read('bar_status'), name, [wifi, 'sleep 31', wifi],
                                          {'podman': 'printf "c1\\n"; rm "$0"'})
            self.assertEqual(len(arrays), 2, result.stderr)
            self.assertIn('containers', [b['name'] for b in arrays[0]])
            self.assertNotIn('containers', [b['name'] for b in arrays[1]])
        # a get_outputs answer jq cannot read, after one that worked, leaves the figures it gave: the 600 px display (91 cells)
        # still shortens the text, where the 1000 cells the fallback would allow leave it whole
        blocks = ('[{"name":"cpu_usage","full_text":"CPU 09%"},{"name":"load","full_text":"LOAD 0.95 0.40 0.36"},'
                  '{"name":"memory","full_text":"RAM 4.5 GiB/61.4 GiB"},{"name":"disk_info","full_text":"/ 259.2 GiB/952.3 GiB"},'
                  '{"name":"volume","full_text":"VOL muted"},{"name":"wireless","full_text":"WIFI  63%"},'
                  '{"name":"time","full_text":"Tue 29 Dec 15:54"}]')

        def run(width, second_fails, reply='not-json'):
            with tempfile.TemporaryDirectory() as name:
                script = self.read('bar_status').replace('fallback_chars=235', 'fallback_chars=1000')
                self.assertIn('fallback_chars=1000', script)
                Path(name, 'out.json').write_text(f'[{{"name":"eDP-1","active":true,"rect":{{"width":{width}}}}}]')
                sway = (f'case "$*" in *get_outputs*) n=$(cat "{name}/n" 2>/dev/null || echo 0); echo $((n + 1)) > "{name}/n"; '
                        f'if [ "$n" -ge 1 ] && [ {int(second_fails)} = 1 ]; then echo {reply}; exit 0; fi; cat "{name}/out.json";; *) echo "[]";; esac')
                arrays, result = self.run_bar(script, name, [blocks, 'sleep 20', blocks], {'swaymsg': sway}, {'SWAYSOCK': 'stub'})
                self.assertEqual(len(arrays), 2, result.stderr)
                return arrays
        cells = lambda arr: sum(len(b['full_text']) + 1 for b in arr)
        # the net rates are the machine's own: left out, as they differ between runs
        without_net = lambda arr: [b for b in arr if b['name'] != 'net']
        whole = run(5000, False)[1]
        kept, answered = run(600, True), run(600, False)
        empty = run(600, True, "''")  # an empty reply is no answer either, where jq would exit 0 and clear the figures
        self.assertEqual(without_net(empty[1]), without_net(answered[1]))
        self.assertEqual(without_net(kept[1]), without_net(answered[1]))
        self.assertLess(cells(answered[1]), cells(whole))  # it did shorten
        self.assertLess(cells(kept[1]), cells(whole))  # and kept the room the first query gave

    def test_bar_net_rates_are_at_most_four_characters(self):
        rate = re.search(r'^rate\(\) \{.*?^\}$', self.read('bar_status'), re.M | re.S).group(0)
        cases = {0: '0K', 1023: '0K', 1536: '1K', 999 * 2**10: '999K', 1000 * 2**10: '0.9M',
                 3 * 2**19: '1.5M', 12 * 2**20: '12M', 999 * 2**20: '999M', 5 * 2**29: '2.5G', 123 * 2**30: '123G'}
        script = rate + ''.join(f'\nrate x {b}; printf "%s|" "$x"' for b in cases)
        result = subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stdout.split('|')[:-1], list(cases.values()), result.stderr)

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 5')
    def test_bar_net_totals_cover_the_windows_the_history_reaches(self):
        script = self.read('bar_status')
        parts = [re.search(r'^%s\(\) \{.*?^\}$' % f, script, re.M | re.S).group(0) for f in ('amount', 'net_sums')]
        # 1 MiB down and 0.1 MiB up every 5 s for 20 minutes, then a 10 minute suspend
        test = '\n'.join(['field() { printf %s "$2"; }', 'sum_at=() sum_rx=() sum_tx=()', *parts, '''
            show() { net_field=; net_sums $(($1 * 1000000)) $(($1 / 5 * 1048576)) $(($1 / 5 * 104858)); echo "$net_field"; }
            for ((s = 0; s <= 1200; s += 5)); do
              case $s in 30 | 60 | 300 | 1200) show $s ;; *) show $s >/dev/null ;; esac
            done
            show 2200
            echo ${#sum_at[@]}
            amount x $((1000 * 1048576)); echo $x'''])
        result = subprocess.run(['bash', '-c', test], capture_output=True, text=True, timeout=60,
                                env=dict(os.environ, LC_ALL='C.UTF-8'))
        lines = result.stdout.splitlines()
        self.assertEqual(lines[:-2], ['SUM ↓ - - - ↑ - - -,', 'SUM ↓ 12M - - ↑ 1.2M - -,', 'SUM ↓ 12M 60M - ↑ 1.2M 6.0M -,',
                                      'SUM ↓ 12M 60M 180M ↑ 1.2M 6.0M 18M,', 'SUM ↓ - - - ↑ - - -,'], result.stderr)
        self.assertLessEqual(int(lines[-2]), 3)  # the suspend left only the newest samples
        self.assertEqual(lines[-1], '0.9G')

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 5')
    def test_bar_net_history_restarts_on_another_card_or_lower_counters(self):
        script = self.read('bar_status')
        parts = [re.search(r'^%s\(\) \{.*?^\}$' % f, script, re.M | re.S).group(0)
                 for f in ('rate', 'amount', 'net_sums', 'net_update')]
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            def card(iface, rx):
                (root / iface / 'statistics').mkdir(parents=True, exist_ok=True)
                (root / iface / 'statistics/rx_bytes').write_text(f'{rx}\n')
                (root / iface / 'statistics/tx_bytes').write_text('0\n')
            def route(iface):
                return f"printf 'head\\n{iface} 00000000 0 3 0 0 1 00000000\\n' >{name}/route"
            card('a', 10)
            card('b', 10)
            net_update = parts[-1].replace('/proc/net/route', f'{name}/route').replace('/sys/class/net', name)
            step = 'net_update; echo ${#sum_at[@]}'
            test = '\n'.join(['field() { :; }', 'net_iface= net_at=0 net_rx=0 net_tx=0 sum_at=() sum_rx=() sum_tx=()',
                              *parts[:-1], net_update, route('a'), step, step,
                              f'echo 5 >{name}/a/statistics/rx_bytes', step, step, route('b'), step])
            result = subprocess.run(['bash', '-c', test], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.stdout.split(), ['1', '2', '1', '2', '1'], result.stderr)

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 5')
    def test_bar_shows_default_route_throughput_before_wifi(self):
        routes = Path('/proc/net/route').read_text().splitlines()[1:]
        if not any(f[1] == f[7] == '00000000' for f in map(str.split, routes)):
            self.skipTest('no IPv4 default route here')
        with tempfile.TemporaryDirectory() as name:
            stubs = Path(name)
            def stub(command, body):
                (stubs / command).write_text('#!/bin/sh\n' + body + '\n')
                (stubs / command).chmod(0o755)
            update = '[{"name":"wireless","full_text":"WIFI"}]'
            stub('i3status', f"printf '{{\"version\":1}}\\n[\\n{update}\\n'; sleep 1; printf ',{update}\\n'")
            for quiet in ['nmcli', 'tailscale', 'rpm', 'virsh', 'podman', 'ps', 'wpctl']:
                stub(quiet, 'exit 1')
            script = stubs / 'bar-status'
            script.write_text(self.read('bar_status_sep9'))  # gaps left alone: the assertions compare neighbouring blocks
            result = subprocess.run(['bash', str(script)], capture_output=True, text=True, timeout=30,
                                    env=dict(os.environ, PATH=f'{stubs}:/usr/bin:/bin', HOME=name))
            self.assertEqual(result.stderr, '')
            first, second = result.stdout.splitlines()[-2:]
            self.assertIn('{"name":"net","full_text":"NET ↓- ↑-"},{"name":"netsum",', first)  # no sample yet
            self.assertRegex(second, r'\{"name":"net","full_text":"NET ↓( {0,2}\d+|\d\.\d)[KMG] ↑( {0,2}\d+|\d\.\d)[KMG]"'
                                     r'(,"color":"#[0-9a-fA-F]{6}")?\},\{"name":"netsum","full_text":"SUM ↓ - - - ↑ - - -"\},\{"name":"wireless"')
            json.loads(second.lstrip(','))

    def test_bar_fields_hold_their_width_while_values_change(self):
        script = self.read('bar_status')
        function = re.search(r'^hold_words\(\) \{.*?^\}$\n', script, re.M | re.S).group(0)
        run = function + ('declare -A held=() held_before=() held_in=(); hold_s=150\n'
                          'show() { hold_words f "$1"; printf "%s|\\n" "$shrunk"; }\n'
                          'SECONDS=0; show "NET 9K"; show "NET 999K"; SECONDS=150; show "NET 9K"; SECONDS=300; show "NET 9K"')
        out = subprocess.run(['bash', '-uc', run], capture_output=True, text=True, check=True, timeout=30).stdout
        # nothing reserved before it was needed; grows at once; holds; shrinks once the room has gone unused for long
        self.assertEqual(out, 'NET 9K|\nNET 999K|\nNET   9K|\nNET 9K|\n')

    def test_bar_holds_each_field_apart_from_the_others(self):
        script = self.read('bar_status')
        functions = ''.join(re.search(rf'^{name}\(\) \{{.*?^\}}$\n', script, re.M | re.S).group(0)
                            for name in ('shrink_text', 'hold_words', 'shrink_line'))
        block = '{"name":"%s","instance":"%s","full_text":"%s"}'
        wide = block % ('disk_info', '/', '/ 259G/952G') + block % ('vpn-nm0', '', 'a-long-vpn-name up')
        narrow = block % ('disk_info', '/tmp', '/tmp 1G/1T') + block % ('vpn-nm0', '', 'lab up')
        run = functions + ('declare -A held=() held_before=() held_in=(); hold_s=150\n'
                           f"for line in '{wide}' '{narrow}'; do shrink_line 0; done; printf %s \"$line\"")
        out = subprocess.run(['bash', '-uc', run], capture_output=True, text=True, check=True, timeout=30).stdout
        self.assertEqual(out, narrow)

    def run_bar(self, script_text, directory, i3status_updates, stubs=None, env=None, timeout=60):
        """Run a rendered Linux bar wrapper against a stub i3status that prints the given update arrays (JSON text;
        a `sleep N` entry moves the script's clock, bash's SECONDS, on by N without waiting); returns the decoded arrays, one
        per update, and the finished process."""
        stub_dir = Path(directory) / 'stubs'
        stub_dir.mkdir(exist_ok=True)
        lines, first = ["printf '{\"version\":1}\\n[\\n'"], True
        for update in i3status_updates:
            if update.startswith('sleep'):
                lines.append(f'echo {update}')
                continue
            quoted = update.replace("'", "'\\''")  # the stub is a shell script: a quote in the JSON must survive
            lines.append(f"printf '%s\\n' '{quoted}'" if first else f"printf ',%s\\n' '{quoted}'")
            first = False
        commands = {'i3status': '\n'.join(lines),
                    **{c: 'exit 1' for c in ('systemctl', 'rpm', 'podman', 'nmcli', 'ps', 'wpctl')}, **(stubs or {})}
        for command, text in commands.items():
            (stub_dir / command).write_text('#!/bin/sh\n' + text + '\n')
            (stub_dir / command).chmod(0o755)
        script = Path(directory) / 'bar-status'
        loop = 'while IFS= read -r line; do\n    prefix=\n'
        self.assertEqual(script_text.count(loop), 1)
        script.write_text(script_text.replace(
            loop, loop + '[[ $line == sleep* ]] && { SECONDS=$((SECONDS + ${line#sleep })); continue; }\n'))
        result = subprocess.run(['bash', str(script)], capture_output=True, text=True, timeout=timeout,
                                env=dict(os.environ, PATH=f'{stub_dir}:{clean_system_path()}', HOME=str(directory), **(env or {})))
        arrays = [json.loads(line.lstrip(',')) for line in result.stdout.splitlines() if line.lstrip(',').startswith('[{')]
        for block in (b for array in arrays for b in array):  # without the padding that holds a field's width
            block['full_text'] = ' '.join(block['full_text'].split())
        return arrays, result

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3, timeout')
    def test_bar_three_vpns_keep_their_order_cache_and_down_colours(self):
        """NetBird (alert_down), Tailscale and a third entry: each field has its own state and colour (only the
        NetBird down is red), and the second update comes from the 15 s cache (each VPN command runs once)."""
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        red, green, yellow = (defaults[f'desktop_alacritty_color_normal_{c}'] for c in ('red', 'green', 'yellow'))
        line = next(l for l in self.read('bar_status_vpns').splitlines() if l.startswith('vpn_alert='))
        self.assertEqual(line.split('#')[0].strip(), 'vpn_alert=(1 0 0 0 )')  # ExpressVPN, hidden, is the third
        wifi = '[{"name":"wireless","full_text":"W"}]'
        for netbird, mullvad, expect in [
                ('Management: Disconnected', 'Connected', [('NetBird down', red), ('Tailscale down', None), ('Mullvad up', green)]),
                ('Management: Connected', 'Disconnected', [('NetBird up', green), ('Tailscale down', None), ('Mullvad down', None)]),
                ('Management: Connected', None, [('NetBird up', green), ('Tailscale down', None), ('Mullvad missing', yellow)])]:
            with self.subTest(netbird=netbird, mullvad=mullvad), tempfile.TemporaryDirectory() as name:
                stubs = {'netbird': f'echo run >> {name}/netbird.calls; echo "{netbird}"',
                         'tailscale': f'echo run >> {name}/tailscale.calls; echo \'{{"BackendState": "Stopped"}}\'; exit 1'}
                if mullvad:
                    stubs['mullvad'] = f'echo run >> {name}/mullvad.calls; echo "{mullvad}"'
                arrays, result = self.run_bar(self.read('bar_status_vpns'), name, [wifi, wifi], stubs)
                self.assertEqual(len(arrays), 2, result.stderr)
                for blocks in arrays:
                    vpn = [(b['full_text'], b.get('color')) for b in blocks if b['name'].startswith('vpn')]
                    self.assertEqual(vpn, expect, result.stderr)
                    self.assertEqual([b['name'] for b in blocks if b['name'].startswith('vpn')], ['vpn0', 'vpn1', 'vpn3'])
                    self.assertEqual(blocks[-1]['name'], 'wireless')  # before the Wi-Fi field
                for command in ('netbird', 'tailscale', 'mullvad'):
                    calls = Path(name, f'{command}.calls')
                    self.assertEqual(calls.read_text().count('run') if calls.exists() else 0, 0 if command == 'mullvad' and not mullvad else 1)

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3, timeout')
    def test_bar_three_vpns_keep_the_last_state_when_a_status_call_times_out(self):
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        red, green = (defaults[f'desktop_alacritty_color_normal_{c}'] for c in ('red', 'green'))
        wifi = '[{"name":"wireless","full_text":"W"}]'
        with tempfile.TemporaryDirectory() as name:
            # an update 15 s later (the cache's age limit): NetBird (down, alert) and Mullvad (up) now time out, Tailscale
            # (timed out before it ever answered) stays "?"
            stubs = {'netbird': f'n=$(cat {name}/nb 2>/dev/null || echo 0); echo $((n + 1)) > {name}/nb; '
                                '[ "$n" = 0 ] || exit 124; echo "Management: Disconnected"',
                     'tailscale': 'exit 124',
                     'mullvad': f'n=$(cat {name}/mv 2>/dev/null || echo 0); echo $((n + 1)) > {name}/mv; '
                                '[ "$n" = 0 ] || exit 124; echo Connected'}
            arrays, result = self.run_bar(self.read('bar_status_vpns'), name, [wifi, 'sleep 15', wifi], stubs, timeout=90)
            self.assertEqual(len(arrays), 2, result.stderr)
            for blocks in arrays:
                vpn = [(b['full_text'], b.get('color')) for b in blocks if b['name'].startswith('vpn')]
                self.assertEqual(vpn, [('NetBird down', red), ('Tailscale ?', None), ('Mullvad up', green)], result.stderr)
            self.assertEqual(Path(name, 'nb').read_text().strip(), '2')

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_vpn_entry_with_alert_down_shows_down_in_red(self):
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        red = defaults['desktop_alacritty_color_normal_red']
        script = self.read('bar_status_alert')
        alert = next(l for l in script.splitlines() if l.startswith('vpn_alert=')).split('#')[0].strip()
        self.assertEqual(alert, 'vpn_alert=(0 0 1 0 )')  # Tailscale, ExpressVPN, Corp, Home
        wifi = '[{"name":"wireless","full_text":"W"}]'
        with tempfile.TemporaryDirectory() as name:
            arrays, result = self.run_bar(script, name, [wifi], {
                'tailscale': 'echo Stopped; exit 1', 'corpvpn': 'echo Down', 'homevpn': 'echo Down'})
            vpn = [(b['full_text'], b.get('color')) for b in arrays[0] if b['name'].startswith('vpn')]
            self.assertEqual(vpn, [('Tailscale down', None), ('Corp down', red), ('Home down', None)], result.stderr)

    def vpn_texts(self, stubs, name='bar_status_extra_vpns'):
        wifi = '[{"name":"wireless","full_text":"W"}]'
        with tempfile.TemporaryDirectory() as directory:
            arrays, result = self.run_bar(self.read(name), directory, [wifi], stubs)
            self.assertEqual(len(arrays), 1, result.stdout + result.stderr)
            self.assertEqual(result.stderr, '')
            return [b['full_text'] for b in arrays[0] if b['name'].startswith('vpn')]

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_shows_an_extra_vpn_only_while_it_is_connected(self):
        down = ['Tailscale down']
        for command, expect in [
                ('echo "Connected to USA - New York"', down + ['ExpressVPN up']),
                ('printf "\\033[1;32;49mConnected to USA\\033[0m\\n"', down + ['ExpressVPN up']),  # coloured output
                ('echo "Not connected"', down), ('exit 1', down), (None, down)]:  # None: not installed
            with self.subTest(command=command):
                stubs = {'tailscale': 'echo Stopped; exit 1', **({'expressvpn': command} if command else {})}
                self.assertEqual(self.vpn_texts(stubs), expect)

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_gives_each_networkmanager_vpn_one_field_under_its_shown_name_and_never_twice(self):
        active = ('wireguard:corp-wg', 'wireguard:wt0', 'wireguard:wg0-mullvad', 'wireguard:tailscale', 'vpn:Office',
                  'vpn:Lab', 'vpn:lab', 'wifi:Home')
        nmcli = 'printf "%s\\n" ' + ' '.join(f'"{a}"' for a in active)
        stubs = {'tailscale': 'echo Stopped; exit 1', 'nmcli': nmcli}
        # ExpressVPN's own entry is hidden (not installed): the connection renamed to it still shows, under the
        # name as the config writes it
        self.assertEqual(self.vpn_texts(stubs),
                         ['Tailscale down', 'Corp up', 'NetBird up', 'Mullvad up', 'expressvpn up', 'Lab up'])
        # while the entry shows, it wins over the connection
        self.assertEqual(self.vpn_texts({**stubs, 'expressvpn': 'echo "Connected to X"'}),
                         ['Tailscale down', 'ExpressVPN up', 'Corp up', 'NetBird up', 'Mullvad up', 'Lab up'])

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_vpn_names_keep_colons_and_never_break_the_json(self):
        """A NetworkManager connection name with a colon (inside or trailing) is shown whole (nmcli -e no), and a tab, a control character,
        a quote, a brace or a backslash in a name (or in a configured VPN's) cannot make the JSON invalid."""
        wifi = '[{"name":"wireless","full_text":"W"}]'
        nmcli = ('[ "$*" = "-t -e no -f TYPE,NAME connection show --active" ] || exit 2; '
                 'printf "vpn:Work: Lab\\nwifi:Home\\nvpn:Tab\\there\\001end\\"q\\\\\\\\b\\nwireguard:wg:0\\nvpn:Edge:\\nvpn:{Br}ace\\n"')
        with tempfile.TemporaryDirectory() as name:
            arrays, result = self.run_bar(self.read('bar_status_quote'), name, [wifi], {'nmcli': nmcli, 'corpvpn': 'exit 1'})
            self.assertEqual(len(arrays), 1, result.stdout + result.stderr)
            texts = {b['name']: b['full_text'] for b in arrays[0]}
            self.assertEqual([t for n, t in texts.items() if n.startswith('vpn-nm')],  # a trailing colon stays
                             ['Work: Lab up', 'Tab here endqb up', 'wg:0 up', 'Edge: up', 'Brace up'])
            self.assertEqual(texts['vpn2'], 'Corp ?')  # the configured name lost its quote and backslash too

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_vpn_that_answers_nothing_shows_a_question_mark(self):
        """A status command that fails with no output (a stopped daemon) says nothing: "?", not "down" (and a red
        alert_down entry is not red); one that prints something unmatched is down."""
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        wifi = '[{"name":"wireless","full_text":"W"}]'
        with tempfile.TemporaryDirectory() as name:
            arrays, result = self.run_bar(self.read('bar_status_alert'), name, [wifi], {
                'tailscale': 'exit 1', 'corpvpn': 'exit 1', 'homevpn': 'echo Down'})
            vpn = [(b['full_text'], b.get('color')) for b in arrays[0] if b['name'].startswith('vpn')]
            self.assertEqual(vpn, [('Tailscale ?', None), ('Corp ?', None), ('Home down', None)], result.stderr)
        with tempfile.TemporaryDirectory() as name:  # whitespace alone is no answer either
            arrays, result = self.run_bar(self.read('bar_status_alert'), name, [wifi], {
                'tailscale': 'echo "  "', 'corpvpn': 'echo Down', 'homevpn': 'echo Down'})
            vpn = [(b['full_text'], b.get('color')) for b in arrays[0] if b['name'].startswith('vpn')]
            self.assertEqual(vpn, [('Tailscale ?', None), ('Corp down', defaults['desktop_alacritty_color_normal_red']),
                                   ('Home down', None)], result.stderr)

    def test_networkmanager_vpn_clicks_open_the_menu_and_editor(self):
        script = self.read('bar_status')
        handlers = script[script.index('name_re='):script.index('\n}\n', script.index('clicks() {')) + 3]
        stubs = """
in_term() { echo "$*" >> "$HOME/log"; }
launch() { echo "$*" >> "$HOME/log"; }
nm-connection-editor() { :; }
nmtui() { :; }
pkill() { :; }
clicks
"""
        with tempfile.TemporaryDirectory() as name:
            result = subprocess.run(['bash', '-c', handlers + stubs], env={'HOME': name, 'PATH': '/usr/bin:/bin'},
                                    input='{"name":"vpn-nm0","button":1}\n,{"name":"vpn-nm0","button":3}\n',
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(Path(name, 'log').read_text().splitlines(), ['nmtui', 'nm-connection-editor'])

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3, setsid')
    def test_bar_right_click_on_a_vpn_block_opens_the_connection_editor(self):
        with tempfile.TemporaryDirectory() as name:
            stubs = Path(name)
            log = stubs / 'log'

            def stub(command, body):
                (stubs / command).write_text('#!/bin/sh\n' + body + '\n')
                (stubs / command).chmod(0o755)
            stub('i3status', "printf '{\"version\":1}\\n[\\n[{\"name\":\"wireless\",\"full_text\":\"W\"}]\\n'; "
                             f"n=0; until [ -f {log} ] && [ \"$(grep -c '^nm-connection-editor' {log})\" -ge 2 ]; do "
                             "n=$((n + 1)); [ $n -lt 200 ] || break; sleep 0.1; done")
            stub('nm-connection-editor', f'echo nm-connection-editor >> {log}')
            stub('pkill', 'exit 0')
            for quiet in ['nmcli', 'tailscale', 'rpm', 'virsh', 'podman', 'ps', 'systemctl', 'wpctl']:
                stub(quiet, 'exit 1')
            script = stubs / 'bar-status'
            script.write_text(self.read('bar_status'))
            clicks = '[\n{"name":"vpn0","button":3}\n,{"name":"vpn","button":3}\n,{"name":"vpn0","button":2}\n'
            result = subprocess.run(['bash', str(script)], input=clicks, capture_output=True, text=True, timeout=30,
                                    env=dict(os.environ, PATH=f'{stubs}:/usr/bin:/bin', HOME=name,
                                             BAR_OWNER_COUNT=str(stubs / 'no-owner-count')))
            self.assertEqual(result.stderr, '')
            self.assertEqual(log.read_text().splitlines(), ['nm-connection-editor'] * 2)

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_reads_the_owner_count_under_xdg_cache_home(self):
        """owner-todo.py writes under an absolute XDG_CACHE_HOME: the bar reads it there, and falls back to ~/.cache
        for a relative one, as owner-todo does."""
        wifi = '[{"name":"wireless","full_text":"W"}]'
        now = int(time.time())
        with tempfile.TemporaryDirectory() as name:
            xdg = Path(name, 'xdg')
            (xdg / 'laptop-setup').mkdir(parents=True)
            (xdg / 'laptop-setup/owner-count').write_text(f'7 {now} 0\n')
            arrays, result = self.run_bar(self.read('bar_status'), name, [wifi], env={'XDG_CACHE_HOME': str(xdg)})
            self.assertEqual(arrays[0][0]['full_text'], 'Owner 7', result.stderr)
            (Path(name, '.cache/laptop-setup')).mkdir(parents=True)
            (Path(name, '.cache/laptop-setup/owner-count')).write_text(f'3 {now} 0\n')
            arrays, result = self.run_bar(self.read('bar_status'), name, [wifi], env={'XDG_CACHE_HOME': 'relative'})
            self.assertEqual(arrays[0][0]['full_text'], 'Owner 3', result.stderr)

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3, timeout')
    def test_bar_bounds_every_external_call_it_makes(self):
        """A command that hangs must not freeze the bar: each update still arrives within a few seconds, with valid JSON
        (a `sleep 30` stub took the whole bar for 30 s before the calls were bounded)."""
        update = '[{"name":"volume","full_text":"VOL 40%"},{"name":"wireless","full_text":"W"}]'
        for command in ('podman', 'nmcli', 'systemctl', 'rpm', 'wpctl', 'ps'):
            with self.subTest(command=command), tempfile.TemporaryDirectory() as name:
                started = time.monotonic()
                try:
                    arrays, result = self.run_bar(self.read('bar_status'), name, [update, update],
                                                  {command: 'sleep 30'}, timeout=15)
                except subprocess.TimeoutExpired:
                    self.fail(f'a hung {command} froze the bar for over 15 s')
                self.assertLess(time.monotonic() - started, 9, f'a hung {command} held the bar')
                self.assertEqual(len(arrays), 2, result.stderr)
                names = [b['name'] for b in arrays[-1]]
                # nothing was learned from the hung call: no wrong value (podman used to show "CTR 0")
                self.assertNotIn('containers', names)
                self.assertIn('wireless', names)
        with self.subTest(command='a VPN status command'), tempfile.TemporaryDirectory() as name:
            started = time.monotonic()
            arrays, result = self.run_bar(self.read('bar_status_alert'), name, [update, update], {'corpvpn': 'sleep 30'}, timeout=15)
            self.assertLess(time.monotonic() - started, 9, 'a hung VPN command held the bar')
            self.assertEqual(len(arrays), 2, result.stderr)
            self.assertIn('Corp ?', [b['full_text'] for b in arrays[-1]])  # nothing was learned from it

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3, timeout')
    def test_bar_keeps_the_last_good_value_when_a_call_times_out(self):
        """CTR, the NetworkManager VPN list and MIC keep what they showed when a later call times out, and a call that
        fails for another reason clears the value."""
        update = '[{"name":"volume","full_text":"VOL 40%"},{"name":"wireless","full_text":"W"}]'
        with tempfile.TemporaryDirectory() as name:
            def once(body, marker):  # answers the first time, then hangs
                return (f'n=$(cat {name}/{marker} 2>/dev/null || echo 0); echo $((n + 1)) > {name}/{marker}; '
                        f'[ "$n" = 0 ] || sleep 30; {body}')
            stubs = {'podman': once('printf "a\\nb\\n"', 'podman'),
                     'nmcli': once('printf "vpn:Corp\\nwifi:Home\\n"', 'nmcli'),
                     'wpctl': once('echo "Volume: 0.50 [MUTED]"', 'wpctl')}
            arrays, result = self.run_bar(self.read('bar_status'), name, [update, 'sleep 30', update], stubs, timeout=90)
            self.assertEqual(len(arrays), 2, result.stderr)
            for blocks in arrays:
                texts = {b['name']: b['full_text'] for b in blocks}
                self.assertEqual((texts.get('containers'), texts.get('vpn-nm0'), texts.get('mic')),
                                 ('CTR 2', 'Corp up', 'MIC muted'), result.stderr)
            self.assertEqual([Path(name, m).read_text().strip() for m in ('podman', 'nmcli', 'wpctl')], ['2', '2', '2'])
        with tempfile.TemporaryDirectory() as name:  # a plain failure the second time clears them
            def then_fails(body, marker):
                return (f'n=$(cat {name}/{marker} 2>/dev/null || echo 0); echo $((n + 1)) > {name}/{marker}; '
                        f'[ "$n" = 0 ] || exit 1; {body}')
            stubs = {'podman': then_fails('printf "a\\nb\\n"', 'podman'),
                     'nmcli': then_fails('printf "vpn:Corp\\n"', 'nmcli'),
                     'wpctl': then_fails('echo "Volume: 0.50"', 'wpctl')}
            arrays, result = self.run_bar(self.read('bar_status'), name, [update, 'sleep 30', update], stubs, timeout=90)
            self.assertEqual(len(arrays), 2, result.stderr)
            first, second = ({b['name'] for b in blocks} for blocks in arrays)
            self.assertLessEqual({'containers', 'vpn-nm0', 'mic'}, first)
            self.assertFalse({'containers', 'vpn-nm0', 'mic'} & second, second)

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3, timeout')
    def test_bar_vpn_command_cannot_eat_the_bars_pipe_or_wait_for_a_leftover_process(self):
        """A VPN status command runs with stdin from /dev/null (it runs inside the loop that reads i3status's pipe: a
        command that reads stdin would eat the next bar update), and a hung one that left a TERM-resistant process in
        its own session holding its output does not hold the bar until that process ends."""
        wifi = '[{"name":"wireless","full_text":"W"}]'
        with tempfile.TemporaryDirectory() as name:
            arrays, result = self.run_bar(self.read('bar_status_alert'), name, [wifi, 'sleep 15', wifi],
                                          {'corpvpn': 'cat >/dev/null; echo Up'}, timeout=90)
            self.assertEqual(len(arrays), 2, result.stderr)  # both updates came through
            self.assertIn('Corp up', [b['full_text'] for b in arrays[0]])
        leftover = 'setsid -f perl -e \'$SIG{TERM} = "IGNORE"; sleep 15\'; sleep 30'
        with tempfile.TemporaryDirectory() as name:
            start = time.monotonic()
            arrays, result = self.run_bar(self.read('bar_status_alert'), name, [wifi], {'corpvpn': leftover}, timeout=40)
            self.assertLess(time.monotonic() - start, 11)  # 2 s limit and 1 s kill grace; a $(...) capture waited the 15 s
            self.assertIn('Corp ?', [b['full_text'] for b in arrays[0]])

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3, timeout')
    def test_bar_vpn_and_networkmanager_states_expire_after_three_timeouts(self):
        """A VPN status command and nmcli that answered once and then time out keep their last state for three
        refreshes (15 s apart, the cache's age limit); the fourth shows "?" and drops the NetworkManager block."""
        wifi = '[{"name":"wireless","full_text":"W"}]'
        with tempfile.TemporaryDirectory() as name:
            def once(body, marker):  # answers the first time, then times out (rc 124)
                return (f'n=$(cat {name}/{marker} 2>/dev/null || echo 0); echo $((n + 1)) > {name}/{marker}; '
                        f'[ "$n" = 0 ] || exit 124; {body}')
            stubs = {'corpvpn': once('echo Up', 'corp'), 'homevpn': 'exit 124',
                     'nmcli': once('printf "vpn:Lab\\n"', 'nmcli')}
            arrays, result = self.run_bar(self.read('bar_status_alert'), name, [wifi, 'sleep 15', wifi, 'sleep 15', wifi, 'sleep 15',
                                                                              wifi, 'sleep 15', wifi], stubs, timeout=170)
            self.assertEqual(len(arrays), 5, result.stderr)
            texts = [{b['name']: b['full_text'] for b in blocks} for blocks in arrays]
            self.assertEqual([t.get('vpn2') for t in texts], ['Corp up'] * 4 + ['Corp ?'], result.stderr)
            self.assertEqual([t.get('vpn-nm0') for t in texts], ['Lab up'] * 4 + [None], result.stderr)
            self.assertEqual({t['vpn3'] for t in texts}, {'Home ?'})  # never answered: "?" throughout
            self.assertEqual(Path(name, 'corp').read_text().strip(), '5')

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3, timeout')
    def test_bar_keeps_the_vm_count_when_systemctl_or_virsh_times_out(self):
        """A systemctl or virsh that times out says nothing about the guests: the count the bar showed stays, instead of
        a partial count or zero."""
        wifi = '[{"name":"wireless","full_text":"W"}]'
        with tempfile.TemporaryDirectory() as name:
            def counted(marker, answers):  # the Nth call runs answers[N - 1]
                cases = ''.join(f'{n}) {body};; ' for n, body in enumerate(answers, 1))
                return (f'n=$(cat {name}/{marker} 2>/dev/null || echo 0); n=$((n + 1)); echo $n > {name}/{marker}; '
                        f'case $n in {cases}*) exit 1;; esac')
            stubs = {'pgrep': 'exit 0',
                     # update 1 answers, update 2: systemctl times out, update 3: systemctl answers and virsh times out
                     'systemctl': 'case "$*" in "is-active --quiet virtqemud.service libvirtd.service") '
                                  + counted('systemctl', ['exit 0', 'exit 124', 'exit 0'])
                                  + ';; *) exit 1;; esac',
                     'virsh': counted('virsh', ['printf "a\\nb\\n"', 'exit 124'])}
            arrays, result = self.run_bar(self.read('bar_status'), name, [wifi, 'sleep 30', wifi, 'sleep 30', wifi], stubs,
                                          env={'XDG_RUNTIME_DIR': name}, timeout=170)
            self.assertEqual(len(arrays), 3, result.stderr)
            self.assertEqual([next((b['full_text'] for b in blocks if b['name'] == 'vms'), None) for blocks in arrays],
                             ['VM 2'] * 3, result.stderr)
            self.assertEqual(Path(name, 'virsh').read_text().strip(), '2')

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_reads_the_cpu_temperature_itself_with_one_decimal(self):
        """The sensor is read by the wrapper (i3status prints whole degrees); the hwmon index may differ from the
        configured path; rounding is to the nearest tenth, half up (100250 -> 100.3); i3status's own colour stays;
        yellow from desktop_i3status_cpu_temp_max (90 here) and red from 101 C otherwise; an unreadable sensor leaves
        the block alone."""
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        red = defaults['desktop_alacritty_color_normal_red']
        yellow = defaults['desktop_alacritty_color_normal_yellow']
        block = '{"name":"cpu_temperature","instance":"0","markup":"none","full_text":"%s"%s}'
        wifi = '{"name":"wireless","full_text":"W"}'

        def temp(sensor, text='100\u00b0C', own_color='', index='hwmon8', file='temp1_input',
                 base='sys/devices/pci0000:00/0000:00:18.3/hwmon', others=(), chip=None, case='bar_status_temp'):
            with tempfile.TemporaryDirectory() as name:
                hwmon = Path(name, base)
                hwmon.mkdir(parents=True)
                if sensor is not None:
                    (hwmon / index).mkdir()
                    (hwmon / index / file).write_text(sensor if isinstance(sensor, str) else f'{sensor}\n')
                    if chip:
                        (hwmon / index / 'name').write_text(f'{chip}\n')
                for other, value in others:  # another chip's sensor under another index of the same directory
                    (hwmon / other).mkdir()
                    (hwmon / other / 'temp1_input').write_text(f'{value}\n')
                text_path = hwmon / 'hwmon8/temp1_input'
                script = self.read(case).replace(BAR_TEMP_PATH, str(text_path))
                self.assertNotEqual(script, self.read(case))
                arrays, result = self.run_bar(script, name, [
                    '[' + block % (text, own_color) + ',' + wifi + ']'])
                self.assertEqual(result.stderr, '')
                return next(b for b in arrays[0] if b['name'] == 'cpu_temperature')
        for milli, shown in [(100375, '100.4\u00b0C'), (100250, '100.3\u00b0C'), (100249, '100.2\u00b0C'),
                             (99999, '100.0\u00b0C'), (45000, '45.0\u00b0C'), (7, '0.0\u00b0C')]:
            with self.subTest(milli=milli):
                got = temp(milli)
                self.assertEqual(got['full_text'], shown)
                self.assertEqual(got.get('color'), yellow if milli > 90000 else None)
        self.assertEqual(temp(45000, '45\u00b0C')['full_text'], '45.0\u00b0C')
        # index drift: the configured hwmon8 is missing, hwmon3 holds the file
        self.assertEqual(temp(61500, index='hwmon3')['full_text'], '61.5\u00b0C')
        # unreadable (no file anywhere, empty, not a number): i3status's block stays as it is
        for sensor in (None, '', 'junk\n', '-5000\n', '123456789\n'):
            with self.subTest(sensor=sensor):
                got = temp(sensor, '77\u00b0C', index='hwmon9' if sensor is None else 'hwmon8')
                self.assertEqual((got['full_text'], got.get('color')), ('77\u00b0C', None))
        # the colour compares the raw reading with the maximum, not the rounded label: as i3status itself does, 90.000 is coloured at 90 and 89.999 is not
        for milli, colour in [(90000, yellow), (90001, yellow), (90049, yellow), (89999, None)]:
            with self.subTest(milli=milli):
                self.assertEqual(temp(milli).get('color'), colour)
        # a /sys/class/hwmon/hwmonN or /sys/devices/virtual/hwmon path names no one device: an index reused by another
        # chip must not be read (its 42 C would show while the CPU is at 100.375): the block stays as i3status wrote it
        for base in ('sys/class/hwmon', 'sys/devices/virtual/hwmon'):
            with self.subTest(base=base):
                got = temp(None, '77\u00b0C', base=base, others=[('hwmon3', 42000)])
                self.assertEqual((got['full_text'], got.get('color')), ('77\u00b0C', None))
                self.assertEqual(temp(100375, base=base, others=[('hwmon3', 42000)])['full_text'], '100.4\u00b0C')  # the file itself
        # i3status 2.15 prints "can't read temp" with no colour for a path that is gone: the wrapper's own reading and
        # threshold replace it, so index drift cannot leave the field stuck on a message or a colour
        got = temp(95000, "can't read temp", index='hwmon3')
        self.assertEqual((got['full_text'], got.get('color')), ('95.0\u00b0C', yellow))
        got = temp(45000, "can't read temp", index='hwmon3')
        self.assertEqual((got['full_text'], got.get('color')), ('45.0\u00b0C', None))
        # the firmware limit (Tctl 100.25) is yellow with the limit at 98 and red above 101; the maximum may lift red
        self.assertEqual(temp(100250, case='bar_status_temp98').get('color'), yellow)
        self.assertEqual(temp(101500, case='bar_status_temp98').get('color'), red)
        self.assertEqual(temp(100999).get('color'), yellow)
        self.assertEqual(temp(101000).get('color'), red)
        # a maximum above 101 is the red threshold and leaves no yellow band: yellow and red never start at one reading
        self.assertIsNone(temp(104999, case='bar_status_temp105').get('color'))
        self.assertEqual(temp(105000, case='bar_status_temp105').get('color'), red)
        # no chip name goes before the number, whatever chip the file belongs to
        self.assertEqual(temp(98500, chip='k10temp')['full_text'], '98.5\u00b0C')
        self.assertEqual(temp(98500, chip='thinkpad')['full_text'], '98.5\u00b0C')
        # i3status's own colour stays, even above the maximum
        self.assertEqual(temp(95000, '95\u00b0C', ',"color":"#112233"')['color'], '#112233')
        self.assertEqual(temp(45000, '45\u00b0C', ',"color":"#112233"')['color'], '#112233')

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_adds_named_gpu_and_ssd_temperatures_after_the_cpu_one(self):
        """GPU (amdgpu) and SSD (nvme) are found by chip name under any hwmon index, one decimal each; with them the
        CPU one is named too; a chip that is absent, asleep or unreadable adds nothing, and with none the CPU number
        stays bare; desktop_status_extra_temps: false keeps it bare as well."""
        block = '{"name":"cpu_temperature","instance":"0","markup":"none","full_text":"44\u00b0C"}'
        wifi = '{"name":"wireless","full_text":"W"}'

        def names(chips, case='bar_status_extra_temps', cpu=43750):
            """chips: (hwmon index, chip name, temp1 text, runtime status or None); returns the updated text of
            every block up to the wireless one."""
            with tempfile.TemporaryDirectory() as name:
                root = Path(name, 'hwmon-root')
                root.mkdir()
                for index, chip, value, runtime in chips:
                    (root / index).mkdir()
                    (root / index / 'name').write_text(chip + '\n')
                    (root / index / 'temp1_input').write_text(value)
                    if runtime:
                        (root / index / 'device/power').mkdir(parents=True)
                        (root / index / 'device/power/runtime_status').write_text(runtime + '\n')
                cpu_file = Path(name, 'cpu/hwmon8/temp1_input')
                cpu_file.parent.mkdir(parents=True)
                cpu_file.write_text(f'{cpu}\n')
                script = self.read(case).replace(BAR_TEMP_PATH, str(cpu_file))
                arrays, result = self.run_bar(script, name, ['[' + block + ',' + wifi + ']'],
                                              env={'BAR_HWMON_ROOT': str(root)})
                self.assertEqual(result.stderr, '')
                return [b['full_text'] for b in arrays[0] if b['name'] != 'wireless'
                        and b['name'].split('_')[-1] in ('temperature', 'GPU', 'SSD')]
        both = [('hwmon2', 'k10temp', '99000\n', None), ('hwmon5', 'nvme', '32850\n', None),
                ('hwmon7', 'amdgpu', '37000\n', 'active')]
        self.assertEqual(names(both), ['CPU 43.8\u00b0C', 'GPU 37.0\u00b0C', 'SSD 32.9\u00b0C'])
        # only one of them: the CPU is named as soon as another reading is shown
        self.assertEqual(names(both[1:2]), ['CPU 43.8\u00b0C', 'SSD 32.9\u00b0C'])
        # asleep GPU is not read; an unreadable or non-numeric file adds nothing; none at all: the bare number
        asleep = [('hwmon7', 'amdgpu', '37000\n', 'suspended')]
        self.assertEqual(names(asleep), ['43.8\u00b0C'])
        # a sleeping GPU does not hide an awake one of the same name; hwmon10 sorts before hwmon2 as text, still found
        self.assertEqual(names([('hwmon10', 'amdgpu', '50000\n', 'suspended'), ('hwmon2', 'amdgpu', '41000\n', 'active')]),
                         ['CPU 43.8\u00b0C', 'GPU 41.0\u00b0C'])
        self.assertEqual(names([('hwmon5', 'nvme', 'junk\n', None), ('hwmon7', 'amdgpu', '\n', None)]), ['43.8\u00b0C'])
        self.assertEqual(names([]), ['43.8\u00b0C'])
        # the first nvme drive only
        self.assertEqual(names([('hwmon4', 'nvme', '30000\n', None), ('hwmon5', 'nvme', '50000\n', None)]),
                         ['CPU 43.8\u00b0C', 'SSD 30.0\u00b0C'])
        self.assertEqual(names(both, case='bar_status_temp'), ['43.8\u00b0C'])  # toggled off

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_narrows_the_gap_between_fields_unless_it_is_swaybars_own_nine(self):
        """Every block, the wrapper's own and i3status's, gets desktop_i3status_separator_width (5); 9 leaves the
        blocks alone."""
        wifi = '[{"name":"wireless","full_text":"W"},{"name":"time","full_text":"T"}]'
        for case, expect in [('bar_status', 5), ('bar_status_sep9', None)]:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as name:
                arrays, result = self.run_bar(self.read(case), name, [wifi])
                self.assertEqual(result.stderr, '')
                self.assertGreaterEqual(len(arrays[0]), 3)  # at least one wrapper field between the two
                self.assertEqual({b.get('separator_block_width') for b in arrays[0]}, {expect})

    @unittest.skipUnless(os.uname().sysname == 'Linux' and shutil.which('jq'), 'the sway bar: Linux-only, reads sway with jq')
    def test_bar_text_follows_the_open_workspaces_in_levels_and_drops_no_field(self):
        """The bar's text gets the room the least wide active output leaves next to the workspace buttons open now (name
        length + 2 each): few workspaces or a wide display, the clear text; more or narrower, shorter a level at a time
        (shorter names, no units, no labels, only the first load average last), no field dropped but the network totals, and those
        only after the last level, a
        count on every agent shown, the VM count at every level; with no sway or jq the assumed width and ten buttons; fit off leaves
        the full text."""
        blocks = ('[{"name":"cpu_usage","full_text":"CPU 09%"},{"name":"load","full_text":"LOAD 0.95 0.40 0.36"},'
                  '{"name":"cpu_temperature","instance":"0","markup":"none","full_text":"44\u00b0C"},'
                  '{"name":"memory","full_text":"RAM 4.5 GiB/61.4 GiB"},{"name":"disk_info","instance":"/","full_text":"/ 259.2 GiB/952.3 GiB"},'
                  '{"name":"disk_info","instance":"/tmp","full_text":"/tmp 812.0 MiB/1.1 TiB"},{"name":"battery","full_text":"BAT 96%"},'
                  '{"name":"volume","full_text":"VOL muted"},'
                  '{"name":"wireless","full_text":"WIFI  63%"},{"name":"time","full_text":"Tue 29 Dec 15:54"}]')
        ps = 'printf "pts/0 claude claude --name a\\npts/1 codex codex\\npts/2 claude claude\\n"'

        def workspaces(names, outputs):
            return json.dumps([{'num': int(n.split(':')[0]), 'name': n, 'focused': n == names[0], 'output': o,
                                'floating_nodes': [{'name': 'a floating window', 'type': 'floating_con'}],
                                'nodes': [{'name': 'a tiled "quoted" window', 'nodes': []}]}
                               for n, o in zip(names, outputs)], indent=2)

        def run(width, names=('1',), wm='sway', outputs=None, displays=None):
            with tempfile.TemporaryDirectory() as name:
                root = Path(name, 'hwmon-root')
                for index, chip, value in [('hwmon5', 'nvme', '32850'), ('hwmon7', 'amdgpu', '37000')]:
                    (root / index).mkdir(parents=True)
                    (root / index / 'name').write_text(chip + '\n')
                    (root / index / 'temp1_input').write_text(value + '\n')
                cpu_file = Path(name, 'cpu/hwmon8/temp1_input')
                cpu_file.parent.mkdir(parents=True)
                cpu_file.write_text('43750\n')
                script = self.read('bar_status_extra_temps').replace(BAR_TEMP_PATH, str(cpu_file))
                script = script.replace('fallback_chars=235', f'fallback_chars={width}')
                self.assertIn(f'fallback_chars={width}', script)
                if width == 0:
                    script = script.replace('fit_text=1', 'fit_text=0')
                self.assertIn('cell_x100=654', script)
                # not the host's battery: a discharging laptop would add its watts
                battery = Path(name, 'bat')
                battery.mkdir()
                (battery / 'status').write_text('Full\n')
                script = re.sub(r'(?m)^battery=.*$', lambda _: f'battery={battery}', script)
                self.assertIn(f'battery={battery}', script)
                Path(name, 'ws.json').write_text(workspaces(list(names), outputs or ['eDP-1'] * len(names)))
                Path(name, 'out.json').write_text(json.dumps([
                    {'name': n, 'active': a, 'power': p, 'rect': {'x': 0, 'y': 0, 'width': w, 'height': 900}}
                    for n, w, a, p in displays or []]))
                ipc = (f'case "$*" in *get_outputs*) {"cat " + name + "/out.json" if displays else "exit 1"};; '
                       f'*) cat "{name}/ws.json";; esac')
                # no libvirt session socket (XDG_RUNTIME_DIR is empty), the system one active: one guest
                arrays, result = self.run_bar(script, name, [blocks], env={
                    'BAR_HWMON_ROOT': str(root), 'XDG_RUNTIME_DIR': str(Path(name, 'run')),
                    'SWAYSOCK': 'stub' if wm == 'sway' else ''}, stubs={
                    'ps': ps, 'virsh': 'echo vm1', 'pgrep': 'exit 0',
                    'systemctl': 'case "$*" in *virtqemud*) exit 0;; *) exit 1;; esac',
                    'swaymsg': ipc if wm == 'sway' else 'exit 1', 'i3-msg': ipc if wm == 'i3' else 'exit 1',
                    'wpctl': 'echo "Volume: 0.40 [MUTED]"', 'podman': 'printf "a\\n"'})
                self.assertEqual(result.stderr, '')
                return arrays[0]
        cells = lambda arr: sum(len(b['full_text']) + 1 for b in arr)
        by_name = lambda arr: {b['name']: b['full_text'] for b in arr if b['name'] not in ('disk_info', 'time')}
        disks = lambda arr: [b['full_text'] for b in arr if b['name'] == 'disk_info']
        full = run(0)
        self.assertEqual(run(0, wm=None), full)
        names_of = lambda arr: [b['name'] for b in arr if b['name'] != 'netsum']  # the totals may go, last
        clear = by_name(full)
        self.assertEqual({k: clear[k] for k in ('load', 'agents', 'temp_GPU', 'memory', 'battery', 'volume', 'wireless')},
                         {'load': 'LOAD 0.95 0.40 0.36', 'agents': 'Claude 2 Codex 1', 'temp_GPU': 'GPU 37.0\u00b0C',
                          'memory': 'RAM 4.5/61', 'battery': 'BAT 96%', 'volume': 'VOL muted', 'wireless': 'WIFI 63%'})
        self.assertEqual(clear['cpu_temperature'], 'CPU 43.8\u00b0C')
        self.assertEqual(clear['vms'], 'VM 1')
        self.assertEqual(disks(full), ['/ 259.2/952.3G', '/tmp 812.0M/1.1T'])
        # the width is the text plus the one button of the one workspace (1 + 2); a cell less and it shortens
        self.assertEqual(run(cells(full) + 3), full)
        # one run per level, each told to fit in one cell less than the last one took
        levels, width = [], cells(full) + 2
        while len(levels) < 9:
            arr = run(width)
            if levels and cells(arr) == cells(levels[-1]):
                break
            levels.append(arr)
            width = cells(arr) + 2
        every = [b['name'] for b in full]
        for arr in levels[:6]:  # shortened, with every field and the totals
            self.assertEqual([b['name'] for b in arr], every)
        # past the last level the totals go, alone (absent on a host with no default route)
        self.assertEqual(len(levels), 6 + ('netsum' in every))
        if 'netsum' in every:
            self.assertEqual(levels.pop(), [b for b in levels[5] if b['name'] != 'netsum'])
        texts = [by_name(arr) for arr in levels]
        # 1 shorter names, a count on every agent; the load averages all stay
        self.assertEqual((texts[0]['agents'], texts[0]['load'], texts[0]['volume'], texts[0]['wireless']),
                         ('CLD 2 CDX 1', 'LOAD 0.95 0.40 0.36', 'VOL off', 'WIFI 63%'))
        # 2 no units
        self.assertEqual((texts[1]['cpu_temperature'], texts[1]['temp_GPU'], texts[1]['battery'], texts[1]['wireless']),
                         ('CPU 43.8', 'GPU 37.0', 'BAT 96', 'WIFI 63'))
        self.assertEqual(disks(levels[1]), ['/ 259.2/952.3', '/tmp 812.0M/1.1T'])  # the unit stays where they differ
        # 3 no label on RAM and BAT; 4 none on CPU usage and LOAD, still three averages
        self.assertEqual((texts[2]['memory'], texts[2]['battery'], texts[2]['cpu_usage']), ('4.5/61', '96', 'CPU 09'))
        self.assertEqual((texts[3]['cpu_usage'], texts[3]['load']), ('09', '0.95 0.40 0.36'))
        # 5 no label on the rest, the agents as counts; 6 only the first load average
        self.assertEqual({k: texts[4][k] for k in ('cpu_temperature', 'temp_GPU', 'temp_SSD', 'volume', 'agents', 'vms')},
                         {'cpu_temperature': '43.8', 'temp_GPU': '37.0', 'temp_SSD': '32.9', 'volume': 'off',
                          'agents': '2/1/0', 'vms': '1'})
        self.assertEqual(texts[4]['load'], '0.95 0.40 0.36')
        self.assertEqual(texts[5]['load'], '0.95')
        self.assertEqual([cells(a) for a in levels], sorted((cells(a) for a in levels), reverse=True))
        # the text follows the workspaces: the same width, more of them, shorter text, still every field
        ten = [str(n) for n in range(10)]
        wide = cells(full) + 3
        many = run(wide, ten)
        self.assertLess(cells(many), cells(full))
        self.assertEqual(names_of(many), names_of(full))
        self.assertNotEqual(by_name(many), clear)
        self.assertEqual(run(wide, ['1', '2']), run(wide - 3, ['1']))  # each button: its name's length + 2
        self.assertEqual(run(wide, wm=None), run(wide, ten))  # no IPC: ten buttons reserved
        # The bar strips number prefixes. A letter takes one cell, a project its whole name.
        self.assertEqual(run(wide, ['11:a']), run(wide, ['1']))
        self.assertEqual(run(wide, ['3:demo']), run(wide - 3, ['1']))
        # the busiest output counts, not all of them added
        self.assertEqual(run(wide, ['1', '2', '3', '4'], outputs=['a', 'a', 'b', 'b']), run(wide - 3, ['1']))
        # ten workspaces at the default width fit with every field
        ten_default = run(235, ten)
        self.assertEqual(names_of(ten_default), names_of(full))
        self.assertLessEqual(cells(ten_default), 235 - 30)
        # the display: its width in logical pixels over 6.54 per character, less the buttons
        px = lambda room: -(-room * 654 // 100)  # least pixel width giving that many characters
        # i3 has the same IPC fields, except for Sway's power flag. Allow exactly one cell too few.
        names = ['1', '2:project', *map(str, range(3, 11)), '11:a']
        buttons = sum(len(n.split(':')[-1]) + 2 for n in names)
        display = [('eDP-1', px(cells(full) + buttons - 1), True, None)]
        self.assertEqual(run(1000, names, displays=display, wm='i3'), levels[0])
        small = [('eDP-1', px(cells(full) + 2), True, True)]
        big = [('DP-1', 2560, True, True)]
        self.assertEqual(run(1, displays=small), levels[0])  # the laptop panel alone: shorter
        self.assertEqual(run(1, displays=[('eDP-1', px(cells(full) + 3), True, True)]), full)
        self.assertEqual(run(1, displays=big, outputs=['DP-1']), full)  # a monitor alone: the clear text
        # both showing: one text for both, the narrower one's room
        self.assertEqual(run(1, names=['1', '2'], outputs=['eDP-1', 'DP-1'], displays=small + big), levels[0])
        # a screen that is off or inactive does not count
        self.assertEqual(run(1, displays=[('eDP-1', px(cells(full) - 50), True, False)] + big, outputs=['DP-1']), full)
        self.assertEqual(run(1, displays=[('eDP-1', px(cells(full) - 50), False, True)] + big, outputs=['DP-1']), full)
        # workspaces on an output sway does not list are ignored
        self.assertEqual(run(1, outputs=['HDMI-A-1'], displays=[('eDP-1', px(cells(full) + 2), True, True)]), full)
        # ten workspaces on the laptop panel alone still keep every field
        panel = run(1, names=ten, displays=[('eDP-1', 1536, True, True)])
        self.assertEqual(names_of(panel), names_of(full))
        self.assertLessEqual(cells(panel), 1536 * 100 // 654 - 30)

    def run_sketchybar_script(self, name, stubs, env=None, stderr=''):
        """Run a rendered SketchyBar script with stub commands first on PATH; returns {item: {key: value}} from the
        stub sketchybar's --set arguments, or None when it never called sketchybar. stderr: a regex it must match."""
        stub_dir = Path(stubs['__dir'])
        for command, body in stubs.items():
            if command != '__dir':
                (stub_dir / command).write_text('#!/bin/sh\n' + body + '\n')
                (stub_dir / command).chmod(0o755)
        out = stub_dir / 'sketchybar.args'
        (stub_dir / 'sketchybar').write_text(f'#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done > {out}\n')
        (stub_dir / 'sketchybar').chmod(0o755)
        script = stub_dir / name
        # The script appends ~/.local/bin, Homebrew's bin, /usr/local/bin and the sbin dirs to PATH: a Mac with Mullvad or
        # podman installed there would answer for a stub the test left out. Drop that tail here (the line itself is
        # asserted in test_sketchybar_three_vpns_each_have_their_own_state_colour_and_cache_entry), so the PATH is the stubs plus a copy of /usr/bin without VPN clients.
        text = re.sub(r'^(PATH=\$\{PATH:-/usr/bin:/bin\}):.*$', r'\1', self.read(name), flags=re.M)
        script.write_text(text)
        result = subprocess.run([SKETCHYBAR_BASH, str(script)], capture_output=True, text=True, timeout=30,
                                env={**os.environ, 'PATH': f'{stub_dir}:{clean_system_path()}', 'HOME': str(stub_dir),
                                     'SKETCHYBAR': str(stub_dir / 'sketchybar'), **(env or {})})
        if stderr:
            self.assertRegex(result.stderr, stderr)
        else:
            self.assertEqual(result.stderr, '')
        if not out.exists():
            return None
        items, current = {}, None
        args = out.read_text().splitlines()
        out.unlink()
        for i, arg in enumerate(args):
            if arg == '--set':
                current = items.setdefault(args[i + 1], {})
            elif current is not None and '=' in arg:
                key, value = arg.split('=', 1)
                current[key] = value
        return items

    def test_sketchybar_status_shows_the_i3status_fields_from_macos_tools(self):
        with tempfile.TemporaryDirectory() as name:
            stubs = {'__dir': name,
                     'iostat': 'printf "      cpu    load average\\n us sy id   1m   5m   15m\\n'
                               '  5  5 90  1.0 1.0 1.0\\n 50 40 10  1.0 1.0 1.0\\n"',
                     'sysctl': '[ "$*" = "-n vm.loadavg hw.memsize kern.memorystatus_vm_pressure_level" ] &&'
                               ' printf "{ 9.50 2.00 3.00 }\\n17179869184\\n4\\n"',
                     'vm_stat': 'printf "Mach Virtual Memory Statistics: (page size of 16384 bytes)\\n'
                                'Pages wired down:  100000.\\nPages purgeable: 0.\\nAnonymous pages: 300000.\\n'
                                'Pages occupied by compressor: 100000.\\n"',
                     'df': 'printf "Filesystem 1024-blocks Used Available Capacity Mounted on\\n"; case "$2" in'
                           ' "/Volumes/My Disk") printf "//me@nas/My Share 1000000 950000 50000 95%% /Volumes/My Disk\\n";;'
                           ' *) printf "/dev/d 1000000 500000 500000 50%% /\\n";; esac',
                     'pmset': 'printf "Now drawing from \'AC Power\'\\n -InternalBattery-0 (id=1)\\t85%%; charging; 1:30 remaining present: true\\n"',
                     'osascript': 'echo "40|true|50"',
                     'defaults': '[ "$*" = "read /Library/Preferences/com.apple.SoftwareUpdate RecommendedUpdates" ] &&'
                                 ' printf \'(\\n    {\\n        "Display Name" = "macOS 27.2.1";\\n'
                                 '        "Display Version" = "27.2.1";\\n        MobileSoftwareUpdate = 1;\\n    }\\n)\\n\'',
                     'system_profiler': 'printf "Wi-Fi:\\n  Current Network Information:\\n    Home:\\n'
                                        '      Signal / Noise: -52 dBm / -93 dBm\\n"',
                     # ucomm whole, comm cut at 16 characters, as macOS prints it before another column
                     'ps': 'case "$*" in *ucomm=*) ;; *) echo "ttys001 /Users/someone/. claude"; exit;; esac; '
                           'printf "ttys001 claude /Users/someone/.local/bin/claude\\n?? codex /opt/bin/codex\\nttys001 claude claude\\nttys002 codex codex\\n'
                           'ttys003 zsh -zsh\\nttys004 claude /opt/bin/claude remote-control --name x\\n?? agy /opt/bin/agy remote-control serve\\nttys005 2.1.358 claude\\n"',
                     'podman': '[ "$1" = ps ] && printf "a1\\nb2\\n"',
                     'tailscale': 'echo \'"BackendState": "Running"\'',
                     'scutil': 'echo \'* (Connected)   ABC PPP --> L2TP "Work VPN" [PPP:L2TP]\'',
                     'route': 'echo "  interface: en0"',
                     'ipconfig': 'echo 10.0.0.5',
                     'networksetup': 'printf "Hardware Port: Wi-Fi\\nDevice: en0\\n"',
                     'netstat': 'printf "Name Mtu Network Address Ipkts Ierrs Ibytes Opkts Oerrs Obytes Coll\\n'
                                'en0 1500 <Link#4> aa:bb 1 0 $RX 1 0 2048 0\\n"'}
            first = self.run_sketchybar_script('sketchybar_status', stubs, {'RX': '1000'})
            defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
            red, yellow, idle = ('0xff' + defaults[k].lstrip('#').lower() for k in (
                'desktop_alacritty_color_normal_red', 'desktop_alacritty_color_normal_yellow',
                'desktop_bar_inactive_ws_text'))
            labels = {item: v.get('label') for item, v in first.items()}
            self.assertEqual((labels['upd'], first['upd']['label.color']), ('Install macOS 27.2.1', yellow))
            self.assertEqual(first['cpu']['icon.drawing'], 'on')  # the separator after UPD
            self.assertEqual(labels['cpu'], 'CPU 90%')
            self.assertEqual(first['cpu']['label.color'], red)  # above 80%
            self.assertEqual(labels['load'], 'LOAD 9.50 2.00 3.00')
            self.assertEqual(first['load']['label.color'], red)  # 1 min load above the CPU count
            self.assertEqual(labels['ram'], 'RAM 7.6/16')  # (300000 + 100000 + 100000) pages of 16 KiB
            # its color is macOS's memory pressure level (critical here), not the fraction; no field of its own
            self.assertEqual(first['ram']['label.color'], red)
            self.assertNotIn('pressure', first)
            self.assertEqual((labels['disk.0'], first['disk.0']['label.color']), ('/ 488.3/976.6M', first['ai']['label.color']))  # plain
            self.assertEqual(first['disk.1'], {'drawing': 'off'})  # /tmp is not a mount point on macOS
            self.assertEqual((labels['disk.2'], first['disk.2']['label.color']), ('/Volumes/My Disk 48.8/976.6M', red))  # 5% free
            self.assertEqual(labels['bat'], 'BAT ⚡85% 1:30')
            self.assertEqual(labels['vol'], 'VOL muted')
            self.assertEqual((labels['mic'], first['mic']['label.color']), ('MIC on', yellow))
            self.assertEqual(labels['ctr'], 'CTR 2')
            # ttys001 counted once; ?? (no terminal) and zsh not at all, but the remote-control daemons are
            self.assertEqual(labels['ai'], 'Claude 3 Codex 1 Gemini 1')
            self.assertEqual(labels['vpn.0'], 'Tailscale up')
            self.assertEqual(labels['vpn.2'], 'Mullvad missing')
            self.assertEqual(labels['vpn.nc.0'], 'Work VPN up')
            self.assertEqual(labels['net'], 'NET ↓- ↑- SUM ↓ - - - ↑ - - -')  # no rate before a previous sample
            self.assertEqual(first['eth'], {'drawing': 'off'})
            self.assertIn(labels['wifi'], ('WIFI -', 'WIFI 82%'))  # the signal is read in the background
            self.assertRegex(labels['time'], r'^\w{3} \d\d \w{3} \d\d:\d\d$')
            self.assertFalse({'todo', 'tz.0'} & set(first))  # the widgets' matters, not the machine's
            time.sleep(1.1)
            second = self.run_sketchybar_script('sketchybar_status', stubs, {'RX': str(1000 + 3 * 2**20)})
            # 3 MiB over the time between the runs: 1.1 s or more on a loaded machine
            self.assertRegex(second['net']['label'], r'^NET ↓(\d\.\dM|\d\dM|\d{3}K) ↑0K SUM ↓ - - - ↑ - - -$')
            self.assertEqual(second['net']['label.color'], first['ai']['label.color'])  # traffic: not dimmed
            self.assertEqual(second['wifi']['label'], 'WIFI 82%')  # (-52 + 110) / 70
            # The 2 s timer within 10 s of a full run: only the fast fields, the rest keep their labels
            routine = self.run_sketchybar_script('sketchybar_status', stubs, {'RX': str(1000 + 3 * 2**20),
                                                                             'SENDER': 'routine'})
            self.assertEqual(set(routine), {'cpu', 'load', 'ram', 'net', 'time'})
            self.assertEqual(routine['net']['label.color'], idle)  # under 1K/s down
            # No battery, no podman machine, no network: those fields hide
            stubs.update({'pmset': 'echo "Now drawing from \'AC Power\'"', 'podman': 'exit 125', 'route': 'exit 1',
                          'ipconfig': 'exit 1', 'osascript': 'echo "40|false|missing value"', 'defaults': 'exit 1'})
            # an update that needs no restart (no MobileSoftwareUpdate), as Command Line Tools
            avail = dict(stubs, defaults='printf \'(\\n    {\\n        "Display Name" = "Command Line Tools";\\n    }\\n)\\n\'')
            for cache in Path(name, '.cache/sketchybar').iterdir():
                cache.unlink()
            self.assertEqual(self.run_sketchybar_script('sketchybar_status', avail, {'RX': '0'})['upd']['label'],
                             'Update available')
            for cache in Path(name, '.cache/sketchybar').iterdir():
                cache.unlink()
            third = self.run_sketchybar_script('sketchybar_status', stubs, {'RX': '0'})
            for item in ('bat', 'ctr', 'net', 'wifi', 'mic'):
                self.assertEqual(third[item], {'drawing': 'off'}, item)
            self.assertEqual(third['upd'], {'drawing': 'off'})
            self.assertEqual(third['vol']['label'], 'VOL 40%')
            self.assertEqual(third['cpu']['icon.drawing'], 'off')  # CPU is first: no separator

    def test_sketchybar_reads_cpu_load_and_ram_after_the_slow_probes(self):
        with tempfile.TemporaryDirectory() as name:
            slow = ('df', 'pmset', 'ps', 'podman', 'scutil', 'defaults', 'tailscale', 'netstat')
            log = f"echo \"${{0##*/}}\" >>'{name}/order'; "
            stubs = {'__dir': name, **{c: log + 'exit 1' for c in slow + ('iostat', 'vm_stat')},
                     'sysctl': log + 'printf "{ 1.00 1.00 1.00 }\\n17179869184\\n1\\n"',
                     'route': 'echo "  interface: en0"', 'ipconfig': 'echo 10.0.0.2',
                     'networksetup': 'printf "Hardware Port: Ethernet\\nDevice: en0\\n"',
                     'system_profiler': 'exit 1', 'ioreg': 'exit 1', 'osascript': 'exit 1'}  # sound: read at the send
            self.run_sketchybar_script('sketchybar_status', stubs)
            order = Path(name, 'order').read_text().split()
            late = ('iostat', 'sysctl', 'vm_stat')
            self.assertIn('netstat', order)
            self.assertEqual(sorted(set(order[-3:])), sorted(late), order)

    def test_sketchybar_update_field_at_each_stage_of_a_macos_update(self):
        def entry(name, version, build=None, macos=True):
            lines = [f'"Display Name" = "{name}";', f'"Display Version" = "{version}";']
            if build:
                lines.append(f'Identifier = "MSU_UPDATE_{build}_patch_{version}_minor";')
            if macos:
                lines.append('MobileSoftwareUpdate = 1;')
            return '    {\n        ' + '\n        '.join(lines) + '\n    }'

        new = entry('macOS 27.3.1', '27.3.1', '26C91')
        tools = entry('Command Line Tools', '27.3', macos=False)
        stages = [  # what Software Update lists, the running build, the field
            ('offered, downloading or ready', [new], '26C62', 'Install macOS 27.3.1'),
            ('installed, list not yet refreshed', [new], '26C91', None),
            ('installed, another update left', [new, tools], '26C91', 'Update available'),
            ('macOS listed after the other update', [tools, new], '26C62', 'Install macOS 27.3.1'),
            ('next macOS offered', [entry('macOS 27.4', '27.4', '26D10')], '26C91', 'Install macOS 27.4'),
            ('running build unknown', [new], '', 'Install macOS 27.3.1'),
            ('list refreshed', [], '26C91', None),
        ]
        quiet = {c: 'exit 1' for c in ('iostat', 'sysctl', 'vm_stat', 'df', 'pmset', 'osascript', 'ps', 'podman', 'scutil',
                                       'route', 'ipconfig', 'networksetup', 'netstat', 'system_profiler', 'ioreg',
                                       'tailscale')}
        for stage, entries, build, label in stages:
            with self.subTest(stage), tempfile.TemporaryDirectory() as name:
                listing = Path(name, 'updates.txt')
                listing.write_text('(\n' + ',\n'.join(entries) + '\n)\n')
                stubs = dict(quiet, __dir=name, defaults=f"cat '{listing}'", sw_vers=f"echo '{build}'")
                upd = self.run_sketchybar_script('sketchybar_status', stubs)['upd']
                if label is None:
                    self.assertEqual(upd['drawing'], 'off')
                else:
                    self.assertEqual((upd['drawing'], upd['label']), ('on', label))

    def test_sketchybar_three_vpns_each_have_their_own_state_colour_and_cache_entry(self):
        """NetBird (alert_down), Tailscale and Mullvad: vpn.0, 1 and 3 each show their own state (only the NetBird down
        is red), a timeout keeps the last state of that VPN only, and the items sit before the service fields in the bar."""
        quiet = {c: 'exit 1' for c in ('iostat', 'sysctl', 'vm_stat', 'df', 'pmset', 'osascript', 'ps', 'podman', 'scutil',
                                       'route', 'ipconfig', 'networksetup', 'netstat', 'defaults',
                                       'system_profiler', 'ioreg', 'pgrep')}
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        red, green, yellow = ('0xff' + defaults[f'desktop_alacritty_color_normal_{c}'].lstrip('#').lower()
                              for c in ('red', 'green', 'yellow'))
        alert = next(l for l in self.read('sketchybar_status_vpns').splitlines() if l.startswith('vpn_alert='))
        self.assertEqual(alert.split('#')[0].strip(), 'vpn_alert=(1 0 0 0 )')
        hang = 'exec perl -e \'$SIG{ALRM} = "IGNORE"; sleep 20\''
        # the harness drops the PATH tail below, so pin it here: Mullvad's app installs its CLI in /usr/local/bin
        path_line = re.search(r'^PATH=(.*)$', self.read('sketchybar_status_vpns'), re.M).group(1)
        self.assertRegex(path_line, r'^\$\{PATH:-/usr/bin:/bin\}:.*:/usr/local/bin:')
        with tempfile.TemporaryDirectory() as name:
            stubs = {'__dir': name, **quiet, 'netbird': 'echo "Management: Disconnected"',
                     'tailscale': 'echo \'"BackendState": "Stopped"\'; exit 1', 'mullvad': 'echo "Connected"'}
            items = self.run_sketchybar_script('sketchybar_status_vpns', stubs)
            self.assertEqual([(items[f'vpn.{n}']['label'], items[f'vpn.{n}'].get('label.color')) for n in (0, 3)],
                             [('NetBird down', red), ('Mullvad up', green)])
            self.assertEqual(items['vpn.1']['label'], 'Tailscale down')
            self.assertNotEqual(items['vpn.1'].get('label.color'), red)  # plain, not red
            keys = [self.vpn_key('sketchybar_status_vpns', i) for i in range(4)]
            self.assertEqual(Path(name, '.cache/sketchybar/vpn').read_text().split('\n')[:4],
                             [f'{k} {s}' for k, s in zip(keys, ('down', 'down', '?', 'up'))])
            self.assertEqual(items['vpn.2'].get('drawing'), 'off')  # ExpressVPN: no tunnel process, no field
            # the cache (15 s): a changed answer is not read before it expires
            stubs.update({'netbird': 'echo "Management: Connected"', 'mullvad': 'exit 1'})
            items = self.run_sketchybar_script('sketchybar_status_vpns', stubs)
            self.assertEqual((items['vpn.0']['label'], items['vpn.3']['label']), ('NetBird down', 'Mullvad up'))
            # expired: NetBird now up, Mullvad (not installed) missing, Tailscale's call times out and keeps "down"
            cache = Path(name, '.cache/sketchybar/vpn')
            os.utime(cache, (time.time() - 60, time.time() - 60))
            (Path(name) / 'mullvad').unlink()
            stubs.pop('mullvad')
            stubs['pgrep'] = 'echo "7 /Applications/ExpressVPN.app/Contents/MacOS/lightway -v"'
            items = self.run_sketchybar_script('sketchybar_status_vpns', {**stubs, 'tailscale': hang})
            self.assertEqual((items['vpn.0']['label'], items['vpn.0']['label.color']), ('NetBird   up', green))  # as wide as the "down" before
            self.assertEqual(items['vpn.1']['label'], 'Tailscale down')  # a timeout keeps the last state
            self.assertEqual((items['vpn.3']['label'], items['vpn.3']['label.color']), ('Mullvad missing', yellow))
            self.assertEqual((items['vpn.2']['label'], items['vpn.2']['drawing']), ('ExpressVPN up', 'on'))
        # a one-entry list left in a cache from a longer one is not read past the end (the bar was configured shorter)
        with tempfile.TemporaryDirectory() as name:
            Path(name, '.cache/sketchybar').mkdir(parents=True)
            Path(name, '.cache/sketchybar/vpn').write_text(
                ''.join(f"{self.vpn_key('sketchybar_status_vpns', i)} up\n" for i in range(4)) + 'vfeed up\n')
            items = self.run_sketchybar_script('sketchybar_status_vpns', {'__dir': name, **quiet})
            self.assertNotIn('vpn.4', items)

    def test_sketchybar_names_each_connected_vpn_service_once(self):
        """One field per macOS VPN service, renamed by desktop_i3status_vpn_names in any case, none for a name that
        already has a field; more than four share the last slot."""
        quiet = {c: 'exit 1' for c in ('iostat', 'sysctl', 'vm_stat', 'df', 'pmset', 'osascript', 'ps', 'podman',
                                       'route', 'ipconfig', 'networksetup', 'netstat', 'defaults', 'system_profiler',
                                       'ioreg', 'netbird', 'pgrep')}

        def services(*names):
            return 'printf "%s\\n" ' + ' '.join(f'\'* (Connected)  ABC VPN "{n}" [IPSec]\'' for n in names)

        for names, expected in (
                (('TAILSCALE', 'WT0', 'One', 'one'), ['NetBird up', 'One up']),
                (('A', 'B', 'C', 'D', 'E', 'F'), ['A up', 'B up', 'C up', 'D up, E up, F up']),
                (('A|B', 'A', 'C*', 'Cx'), ['A|B up', 'A up', 'C* up', 'Cx up'])):
            with self.subTest(names=names), tempfile.TemporaryDirectory() as name:
                items = self.run_sketchybar_script('sketchybar_status', {
                    '__dir': name, **quiet, 'netbird': 'exit 1', 'tailscale': 'echo \'"BackendState": "Running"\'',
                    'mullvad': 'echo Connected', 'scutil': services(*names)})
                self.assertEqual([items[f'vpn.nc.{i}'].get('label') for i in range(4) if f'vpn.nc.{i}' in items
                                  and items[f'vpn.nc.{i}'].get('drawing') != 'off'], expected)

    def run_sketchybarrc(self, config):
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            cache = home / '.cache/sketchybar'
            cache.mkdir(parents=True)
            log = home / 'calls'
            rc = re.sub(r'^sketchybar=.*$', 'sketchybar="$HOME/sketchybar"', self.read(config), flags=re.M)
            (home / 'sketchybar').write_text('#!/bin/sh\necho "$*" >> "$HOME/calls"\n')
            (home / 'sketchybar').chmod(0o755)
            (home / 'rc').write_text(rc)
            result = subprocess.run(['bash', str(home / 'rc')], env=dict(os.environ, HOME=name),
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            return log.read_text()

    def test_sketchybarrc_leaves_the_callers_cache_alone(self):
        with tempfile.TemporaryDirectory() as outer:
            cache = Path(outer, '.cache/sketchybar')
            cache.mkdir(parents=True)
            for field in ('fields', 'widths'):
                (cache / field).write_text('live')
            with patch.dict(os.environ, HOME=outer):
                self.run_sketchybarrc('sketchybarrc')
            for field in ('fields', 'widths'):
                self.assertEqual((cache / field).read_text(), 'live')

    def test_sketchybarrc_three_vpns_come_before_the_connected_services(self):
        calls = self.run_sketchybarrc('sketchybarrc_vpns')
        right = re.findall(r'--add item (\S+) right', calls)[::-1]
        self.assertEqual(right[right.index('ai') + 1:right.index('net')], ['vpn.0', 'vpn.1', 'vpn.2', 'vpn.3', 'vpn.nc.0', 'vpn.nc.1', 'vpn.nc.2', 'vpn.nc.3'])
        self.assertIn('--set vpn.nc.0 drawing=off', calls)  # service fields hide until one connects

    def test_sketchybar_vpn_that_answers_nothing_is_unknown_and_a_stale_state_expires(self):
        """A status command that prints nothing (a stopped daemon) is "?" at once, not "down" and not red (NetBird has
        alert_down); a timeout keeps the last state for three refreshes, then "?"."""
        quiet = {c: 'exit 1' for c in ('iostat', 'sysctl', 'vm_stat', 'df', 'pmset', 'osascript', 'ps', 'podman', 'scutil',
                                       'route', 'ipconfig', 'networksetup', 'netstat', 'defaults',
                                       'system_profiler', 'ioreg', 'pgrep')}
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        colours = {'0xff' + defaults[f'desktop_alacritty_color_normal_{c}'].lstrip('#').lower()
                   for c in ('red', 'green', 'yellow')}
        hang = 'exec perl -e \'$SIG{ALRM} = "IGNORE"; sleep 20\''
        with tempfile.TemporaryDirectory() as name:
            stubs = {'__dir': name, **quiet, 'netbird': 'exit 1', 'tailscale': 'echo "  "', 'mullvad': 'echo "Connected"'}
            items = self.run_sketchybar_script('sketchybar_status_vpns', stubs)
            self.assertEqual([items[f'vpn.{n}']['label'] for n in (0, 1, 3)], ['NetBird ?', 'Tailscale ?', 'Mullvad up'])
            for n in (0, 1):
                self.assertNotIn(items[f'vpn.{n}'].get('label.color'), colours)
            keys = [self.vpn_key('sketchybar_status_vpns', i) for i in range(4)]
            self.assertEqual(Path(name, '.cache/sketchybar/vpn').read_text().split('\n')[:4],
                             [f'{k} {s}' for k, s in zip(keys, ('?', '?', '?', 'up'))])
            # an expired cache and a timeout: "up" with two misses so far is kept (the third miss), with three it is "?"
            cache = Path(name, '.cache/sketchybar/vpn')
            for line, label, written in (('1 up 2', 'Tailscale up', '1 up 3'), ('1 up 3', 'Tailscale  ?', '1 ?'),
                                         ('1 up', 'Tailscale up', '1 up 1')):
                with self.subTest(line=line):
                    cache.write_text(keys[1] + line[1:] + '\n')
                    os.utime(cache, (time.time() - 60, time.time() - 60))
                    items = self.run_sketchybar_script('sketchybar_status_vpns', {**stubs, 'tailscale': hang})
                    self.assertEqual(items['vpn.1']['label'], label)
                    self.assertIn(keys[1] + written[1:], cache.read_text().splitlines())

    def test_sketchybar_bounds_the_network_battery_and_update_probes(self):
        """Each of networksetup, ipconfig, route, netstat, pmset, ioreg and defaults is hung on its own while the
        others answer: the bar finishes in seconds and the field that probe feeds stays as it was (ETH and WIFI after
        networksetup or ipconfig, NET after route or netstat, the battery without a draw after ioreg, the update
        warning after defaults). A pmset that fails for another reason (255) hides the battery."""
        quiet = {c: 'exit 1' for c in ('iostat', 'sysctl', 'vm_stat', 'df', 'osascript', 'ps', 'podman', 'scutil',
                                       'system_profiler')}
        hang = 'exec perl -e \'$SIG{ALRM} = "IGNORE"; sleep 60\''
        answers = {
            'networksetup': 'printf "Hardware Port: Ethernet\\nDevice: en5\\n"',
            'ipconfig': 'echo 10.0.0.9',
            'route': 'printf "   route to: default\\n   interface: en5\\n"',
            'netstat': 'printf "Name Mtu Network Address Ipkts Ierrs Ibytes Opkts Oerrs Obytes Coll\\n'
                       'en5 1500 <Link#7> aa:bb 10 0 1000 20 0 2000 0\\n"',
            'pmset': 'printf "Now drawing from Battery Power\\n -InternalBattery-0 (id=1)\\t85%%; discharging; 4:00 remaining present: true\\n"',
            'ioreg': 'printf "    \\"Amperage\\" = 18446744073709550616\\n    \\"Voltage\\" = 12000\\n"',
            'defaults': 'printf "(\\n    {\\n        MobileSoftwareUpdate = 1;\\n    }\\n)\\n"'}

        def run(name, **replaced):
            start = time.monotonic()
            items = self.run_sketchybar_script('sketchybar_status', {'__dir': name, **quiet, **answers, **replaced})
            self.assertLess(time.monotonic() - start, 45)  # one probe cut off at 2 s; unbounded it would hold the bar 60 s; wide for a loaded host
            self.assertIn('time', items)
            return items

        with tempfile.TemporaryDirectory() as name:  # every probe answers
            items = run(name)
            self.assertEqual((items['eth']['label'], items['net']['label'], items['bat']['label'], items['upd']['label']),
                             ('ETH 10.0.0.9', 'NET ↓- ↑- SUM ↓ - - - ↑ - - -', 'BAT 85% 4:00 12W', 'Install macOS'))
        for probe in ('networksetup', 'ipconfig'):
            with self.subTest(hung=probe), tempfile.TemporaryDirectory() as name:
                items = run(name, **{probe: hang})
                self.assertNotIn('eth', items)  # nothing was learned: the fields stay as they were
                self.assertNotIn('wifi', items)
                self.assertFalse(Path(name, '.cache/sketchybar/links').exists())
        for probe in ('route', 'netstat'):
            with self.subTest(hung=probe), tempfile.TemporaryDirectory() as name:
                items = run(name, **{probe: hang})
                self.assertEqual(items['eth']['label'], 'ETH 10.0.0.9')
                self.assertNotIn('net', items)  # neither dashes nor another interface's rates replace the last NET
                self.assertFalse(Path(name, '.cache/sketchybar/net').exists())
        with self.subTest(hung='pmset'), tempfile.TemporaryDirectory() as name:
            self.assertNotIn('bat', run(name, pmset=hang))
        with self.subTest(failed='pmset'), tempfile.TemporaryDirectory() as name:
            self.assertEqual(run(name, pmset='exit 255')['bat'], {'drawing': 'off'})  # not a timeout: the field goes
        with self.subTest(hung='ioreg'), tempfile.TemporaryDirectory() as name:
            self.assertEqual(run(name, ioreg=hang)['bat']['label'], 'BAT 85% 4:00')  # no draw, the rest still shown
        for token, label in (('other', 'Update available'), ('macos 27.3.1', 'Install macOS 27.3.1')):
            with self.subTest(hung='defaults', token=token), tempfile.TemporaryDirectory() as name:
                cache = Path(name, '.cache/sketchybar')
                cache.mkdir(parents=True)
                (cache / 'upd').write_text(token + '\n')
                os.utime(cache / 'upd', (time.time() - 120, time.time() - 120))
                self.assertEqual(run(name, defaults=hang)['upd']['label'], label)  # the cached warning stays

    def test_sketchybar_keeps_connected_vpn_services_when_scutil_times_out(self):
        """A scutil timeout keeps the connected services for at most three refreshes. A scutil that
        fails some other way drops them, and a status command that dies with 255 is "?" at once, not a timeout."""
        quiet = {c: 'exit 1' for c in ('iostat', 'sysctl', 'vm_stat', 'df', 'pmset', 'osascript', 'ps', 'podman',
                                       'route', 'ipconfig', 'networksetup', 'netstat', 'defaults', 'system_profiler',
                                       'ioreg', 'netbird', 'tailscale')}
        hang = 'exec perl -e \'$SIG{ALRM} = "IGNORE"; sleep 20\''
        connected = 'printf "* (Connected)  ABC VPN \\"Corp VPN\\" [IPSec]\\n"'
        with tempfile.TemporaryDirectory() as name:
            cache = Path(name, '.cache/sketchybar/vpn')
            cache.parent.mkdir(parents=True)
            up = 'Corp VPN up'
            for scutil, label in [(connected, up), (hang, up), ('exit 124', up), ('exit 124', up), ('exit 124', None),
                                  (connected, up), ('exit 124', up), ('exit 1', None)]:
                with self.subTest(scutil=scutil):
                    items = self.run_sketchybar_script('sketchybar_status_vpns', {
                        '__dir': name, **quiet, 'mullvad': 'echo Connected', 'scutil': scutil})
                    if label:
                        self.assertEqual(items['vpn.nc.0']['label'], label)
                    else:
                        self.assertEqual(items['vpn.nc.0'], {'drawing': 'off'})
                    os.utime(cache, (time.time() - 60, time.time() - 60))  # the next run asks again
        with tempfile.TemporaryDirectory() as name:  # 255 is an answer of "nothing", whatever the last state was
            cache = Path(name, '.cache/sketchybar/vpn')
            cache.parent.mkdir(parents=True)
            cache.write_text(self.vpn_key('sketchybar_status_vpns', 1) + ' up\n')
            os.utime(cache, (time.time() - 60, time.time() - 60))
            items = self.run_sketchybar_script('sketchybar_status_vpns', {
                '__dir': name, **quiet, 'tailscale': 'exit 255', 'scutil': 'exit 1'})
            self.assertEqual(items['vpn.1']['label'], 'Tailscale ?')

    def vpn_key(self, script, index):
        return re.search(r'^vpn_key=\((.*?) \)', self.read(script), re.M).group(1).split()[index]

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_shows_one_field_per_shown_name_and_alert_entries_while_down(self):
        stubs = {'tailscale': 'echo Stopped; exit 1', 'abvpn': 'echo Up', 'abvpn2': 'echo Up', 'abvpn3': 'echo Up',
                 'alarmvpn': 'echo Off', 'nmcli': 'echo \'vpn:A"B\''}
        self.assertEqual(self.vpn_texts(stubs, 'bar_status_dup_vpns'), ['Tailscale down', 'AB up', 'Alarm down'])

    def test_sketchybar_shows_one_field_per_shown_name_and_drops_it_from_the_services(self):
        quiet = {c: 'exit 1' for c in ('iostat', 'sysctl', 'vm_stat', 'df', 'pmset', 'osascript', 'ps', 'podman',
                                       'route', 'ipconfig', 'networksetup', 'netstat', 'defaults', 'system_profiler',
                                       'ioreg', 'netbird', 'tailscale')}
        services = ''.join(f'* (Connected)  X VPN "{n}" [IPSec]\n' for n in ('expressvpn', 'ALARM', 'Other', 'other'))
        stubs = {**quiet, 'abvpn': 'echo Up', 'abvpn2': 'echo Up', 'abvpn3': 'echo Up', 'alarmvpn': 'echo Off',
                 'scutil': f"cat <<'EOF'\n{services}EOF"}
        for pgrep, nc in (('echo "7 /Applications/ExpressVPN.app/Contents/MacOS/lightway"', ['Other up']),
                          ('exit 1', ['expressvpn up', 'Other up'])):  # hidden: the service is its only field
            with self.subTest(pgrep=pgrep), tempfile.TemporaryDirectory() as name:
                items = self.run_sketchybar_script('sketchybar_status_dup_vpns',
                                                   {'__dir': name, **stubs, 'pgrep': pgrep})
                shown = [v['label'] for k, v in items.items()
                         if re.fullmatch(r'vpn\.\d', k) and v.get('drawing') == 'on']
                express = ['ExpressVPN up'] if 'lightway' in pgrep else []
                self.assertEqual(sorted(shown), sorted(['AB up', 'Alarm down', 'Tailscale ?'] + express))
                self.assertEqual([items[f'vpn.nc.{i}']['label'] for i in range(4)
                                  if items[f'vpn.nc.{i}'].get('drawing') == 'on'], nc)

    def test_sketchybar_cached_vpn_states_follow_their_entry_not_its_place(self):
        quiet = {c: 'exit 1' for c in ('iostat', 'sysctl', 'vm_stat', 'df', 'pmset', 'osascript', 'ps', 'podman', 'scutil',
                                       'route', 'ipconfig', 'networksetup', 'netstat', 'defaults', 'system_profiler',
                                       'ioreg', 'pgrep')}
        with tempfile.TemporaryDirectory() as name:
            cache = Path(name, '.cache/sketchybar/vpn')
            cache.parent.mkdir(parents=True)
            cache.write_text('2 up\n3 up\n')  # the index-keyed cache of before an upgrade: place 2 is ExpressVPN now
            items = self.run_sketchybar_script('sketchybar_status_vpns', {'__dir': name, **quiet})
            self.assertEqual([k for k in items if re.fullmatch(r'vpn\.\d', k)], [])
        keys = [self.vpn_key('sketchybar_status_vpns', i) for i in range(4)]
        self.assertEqual(len(set(keys)), 4)
        # the same entry keeps its key at another place in another list
        self.assertEqual(self.vpn_key('sketchybar_status_dup_vpns', 1), self.vpn_key('sketchybar_status_vpns', 2))

    def test_express_vpn_pgrep_command_is_the_same_in_defaults_tasks_and_parser(self):
        line = re.search(r'^vpn_cmd_2=\((.*)\)$', self.read('sketchybar_status_vpns'), re.M).group(1)
        command = shlex.split(line)
        spec = importlib.util.spec_from_file_location('parse_config', ROOT / 'scripts/parse-config.py')
        parser = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(parser)
        self.assertEqual(command, parser.VPN_EXACT_COMMAND)
        tasks = (ROOT / 'roles/desktop/tasks/main.yml').read_text()
        literals = re.findall(r"reject\('eq', (\['pgrep'.*?'\])\)", tasks)
        self.assertEqual([ast.literal_eval(t) for t in literals], [command, command])

    def test_sketchybarrc_connected_only_vpns_start_hidden(self):
        hidden = re.findall(r'--set (vpn\.\d+) drawing=off', self.read('sketchybarrc_dup_vpns'))
        self.assertEqual(sorted(hidden), ['vpn.1', 'vpn.4'])  # ExpressVPN and ab; alert_down ones are always

    def test_sketchybar_click_cuts_off_a_hung_osascript(self):
        with tempfile.TemporaryDirectory() as name:
            stubs = Path(name)
            log = stubs / 'log'
            for command, body in {'osascript': 'exec perl -e \'$SIG{ALRM} = "IGNORE"; sleep 20\'',
                                  'status.sh': f'echo "status $SENDER" >> {log}'}.items():
                (stubs / command).write_text('#!/bin/sh\n' + body + '\n')
                (stubs / command).chmod(0o755)
            script = stubs / 'click.sh'
            script.write_text(re.sub(r'^plugins=.*$', f'plugins={name}', self.read('sketchybar_click'), flags=re.M))
            for item in ('vol', 'mic'):
                with self.subTest(item=item):
                    start = time.monotonic()
                    result = subprocess.run([SKETCHYBAR_BASH, str(script), item], capture_output=True, text=True, timeout=30,
                                            env={**os.environ, 'PATH': f'{name}:/usr/bin:/bin', 'HOME': name,
                                                 'BUTTON': 'left'})
                    self.assertLess(time.monotonic() - start, 12)  # one osascript is cut off at 2 s (the MIC click's read; it then sets nothing)
                    self.assertEqual(result.stderr, '')

    def test_sketchybar_cache_written_before_the_clock_was_set_back_is_not_fresh(self):
        quiet = {c: 'exit 1' for c in ('iostat', 'sysctl', 'vm_stat', 'df', 'pmset', 'osascript', 'ps', 'podman', 'scutil',
                                       'route', 'ipconfig', 'networksetup', 'netstat', 'system_profiler', 'ioreg')}
        with tempfile.TemporaryDirectory() as name:
            cache = Path(name, '.cache/sketchybar')
            cache.mkdir(parents=True)
            later = (time.time() + 3600,) * 2
            for stamp in ('slow', 'upd'):
                (cache / stamp).write_text('')
                os.utime(cache / stamp, later)
            stubs = {'__dir': name, **quiet,
                     'defaults': 'printf \'(\\n    {\\n        "Display Name" = "Command Line Tools";\\n    }\\n)\\n\''}
            items = self.run_sketchybar_script('sketchybar_status', stubs, {'SENDER': 'routine'})
            self.assertEqual(items['upd'].get('label'), 'Update available')  # a slow field, asked again

    def test_sketchybar_status_shows_accented_volumes(self):
        """/Volumes/Données shows though config.yml has it in NFC and df prints the volume's NFD name; a control
        character is dropped from a name; an ASCII name that is not a mount point still hides."""
        self.assertNotIn('\x07', self.read('sketchybar_status_unicode'))
        quiet = {c: 'exit 1' for c in ('iostat', 'sysctl', 'vm_stat', 'pmset', 'osascript', 'ps', 'podman', 'scutil',
                                       'route', 'ipconfig', 'networksetup', 'netstat', 'defaults',
                                       'system_profiler', 'ioreg')}
        # The NFD mount points df prints, each quoted for the stub's shell
        nfd = '"$(printf \'/Volumes/Donne\\314\\201es\')"'
        party = '"$(printf \'/Volumes/Cafe\\314\\201 \\360\\237\\216\\211\')"'  # Apple's iconv cannot convert the emoji
        with tempfile.TemporaryDirectory() as name:
            items = self.run_sketchybar_script('sketchybar_status_unicode', {
                '__dir': name, **quiet,
                'df': 'printf "Filesystem 1024-blocks Used Available Capacity Mounted on\\n"; case "$2" in'
                      f' "$(printf \'/Volumes/Donn\\303\\251es\')"|{nfd}) printf "/dev/d2 1000000 500000 500000 50%% %s\\n" {nfd};;'
                      ' /Volumes/BellDisk) printf "/dev/d3 1000000 500000 500000 50%% /Volumes/BellDisk\\n";;'
                      f' "$(printf \'/Volumes/Caf\\303\\251 \\360\\237\\216\\211\')"|{party})'
                      f' printf "/dev/d4 1000000 500000 500000 50%% %s\\n" {party};;'
                      ' *) printf "/dev/d 1000000 500000 500000 50%% /\\n";; esac'})
        self.assertEqual(items['disk.0']['label'], '/ 488.3/976.6M')
        self.assertEqual(items['disk.1']['label'], '/Volumes/Données 488.3/976.6M')  # as typed, the trailing slash dropped
        self.assertEqual(items['disk.2']['label'], '/Volumes/BellDisk 488.3/976.6M')
        self.assertEqual(items['disk.3'], {'drawing': 'off'})  # /Volumes/Plain: df reports /, not a mount point
        self.assertEqual(items['disk.4']['label'], '/Volumes/Café \U0001f389 488.3/976.6M')

    def test_sketchybar_status_edge_cases(self):
        quiet = {c: 'exit 1' for c in ('iostat', 'sysctl', 'vm_stat', 'df', 'pmset', 'osascript', 'ps', 'podman', 'scutil',
                                       'route', 'ipconfig', 'networksetup', 'netstat', 'defaults',
                                       'system_profiler', 'ioreg')}
        with tempfile.TemporaryDirectory() as name:
            # A volume key: only VOL, without the slow full run
            items = self.run_sketchybar_script('sketchybar_status', {'__dir': name, **quiet,
                                                                     'osascript': 'echo "55|false|0"',
                                                                     'iostat': 'sleep 5'}, {'SENDER': 'volume_change'})
            fg = items['vol']['label.color']
            self.assertEqual([items[i].pop('label.width') for i in ('vol', 'mic')], ['68', '84'])
            self.assertEqual(items, {'vol': {'label': 'VOL 55%', 'label.color': fg, 'drawing': 'on'},
                                     'mic': {'label': 'MIC muted', 'label.color': fg, 'drawing': 'on'}})
        with tempfile.TemporaryDirectory() as name:
            # A hung VPN CLI that ignores SIGALRM (as Go programs do), started by a wrapper that leaves a child holding
            # the output pipe, is killed with its children after 2 s; a timeout says nothing about the VPN, so with no
            # earlier state it reads "?" (a busy machine once showed a connected NetBird as down). A podman killed by a signal
            # is a failure: no CTR field, not "CTR 0". A df hung on a network mount is cut off too: that disk hides.
            start = time.monotonic()
            hang = 'exec perl -e \'$SIG{ALRM} = "IGNORE"; sleep 20\''
            # survives the group kill, as a df stuck in the kernel on a hung mount does, and keeps stdout open
            survivor = 'perl -e \'setpgrp; sleep 20\' &\n'
            items = self.run_sketchybar_script('sketchybar_status', {
                '__dir': name, **quiet, 'podman': 'kill -SEGV $$', 'df': survivor + hang,
                'tailscale': 'sleep 20 &\n' + hang})
            self.assertLess(time.monotonic() - start, 15)  # three disks and the VPN, 2 s each at most
            self.assertEqual(items['vpn.0']['label'], 'Tailscale ?')
            self.assertEqual(items['ctr'], {'drawing': 'off'})
            self.assertEqual(items['disk.0'], {'drawing': 'off'})
            # with an earlier "up" (an expired cache), a timeout keeps it
            cache = Path(name, '.cache/sketchybar/vpn')
            cache.write_text(self.vpn_key('sketchybar_status', 0) + ' up\n')
            os.utime(cache, (time.time() - 60, time.time() - 60))
            items = self.run_sketchybar_script('sketchybar_status', {'__dir': name, **quiet, 'tailscale': hang})
            self.assertEqual(items['vpn.0']['label'], 'Tailscale up')
        with tempfile.TemporaryDirectory() as name:
            # A VPN tunnel holds the default route: the Wi-Fi link shows, its counters read without an Address column
            stubs = {'__dir': name, **quiet, 'route': 'echo "  interface: utun4"',
                     'ipconfig': '[ "$2" = en0 ] && echo 10.0.0.5',
                     'networksetup': 'printf "Hardware Port: Wi-Fi\\nDevice: en0\\n"',
                     'netstat': 'printf "Name Mtu Network Address Ipkts Ierrs Ibytes Opkts Oerrs Obytes Coll\\n'
                                'en0 1500 <Link#4> 1 0 $RX 1 0 2048 0\\n"',
                     'pmset': 'printf " -InternalBattery-0 (id=1)\\t100%%; charged; 0:00 remaining present: true\\n"'}
            items = self.run_sketchybar_script('sketchybar_status', stubs, {'RX': '1000'})
            self.assertEqual(items['net']['label'], 'NET ↓- ↑- SUM ↓ - - - ↑ - - -')
            self.assertEqual(items['wifi']['label'], 'WIFI -')  # no signal reading
            self.assertEqual(items['bat']['label'], 'BAT 100%')  # full: no time left, as on Linux
            time.sleep(1.1)
            stubs['pmset'] = 'printf " -InternalBattery-0 (id=1)\\t80%%; AC attached; not charging present: true\\n"'
            items = self.run_sketchybar_script('sketchybar_status', stubs, {'RX': str(1000 + 2**20)})
            self.assertRegex(items['net']['label'], r'^NET ↓(\d{3}K|1\.0M) ↑0K SUM ↓ - - - ↑ - - -$')  # 1 MiB over the en0 counters
            self.assertEqual(items['bat']['label'], 'BAT  80%')  # held below full: not charging, no ⚡
            # Discharging: the draw in watts from the smart battery (-1500 mA read unsigned, at 12 V)
            stubs['pmset'] = 'printf " -InternalBattery-0 (id=1)\\t50%%; discharging; 2:10 remaining present: true\\n"'
            stubs['ioreg'] = ('printf \'    "Amperage" = 18446744073709550116\\n    "Voltage" = 12000\\n'
                              '    "InstantAmperage" = 1\\n\'')
            items = self.run_sketchybar_script('sketchybar_status', stubs, {'RX': str(1000 + 2**20)})
            self.assertEqual(items['bat']['label'], 'BAT  50% 2:10 18W')
        with tempfile.TemporaryDirectory() as name:
            # A podman that hangs past its 5 s keeps the last count (an expired cache) instead of hiding CTR
            cache = Path(name, '.cache/sketchybar')
            cache.mkdir(parents=True)
            (cache / 'ctr').write_text('3\n')
            os.utime(cache / 'ctr', (time.time() - 60, time.time() - 60))
            start = time.monotonic()
            items = self.run_sketchybar_script('sketchybar_status', {
                '__dir': name, **quiet, 'podman': 'exec perl -e \'$SIG{ALRM} = "IGNORE"; sleep 20\''})
            self.assertLess(time.monotonic() - start, 12)
            self.assertEqual(items['ctr']['label'], 'CTR 3')
        with tempfile.TemporaryDirectory() as name:
            # Caches from an older config (a longer VPN list) or a torn write: skipped, never an abort of the update
            cache = Path(name, '.cache/sketchybar')
            cache.mkdir(parents=True)
            (cache / 'vpn').write_text(self.vpn_key('sketchybar_status', 0) + ' up\nv7 up\n-1 up\nx\n\n')
            (cache / 'net').write_text('abc en0 x y\n')
            items = self.run_sketchybar_script('sketchybar_status', {
                '__dir': name, **quiet, 'route': 'echo "  interface: en0"', 'ipconfig': 'echo 10.0.0.5',
                'networksetup': 'printf "Hardware Port: Wi-Fi\\nDevice: en0\\n"',
                'netstat': 'printf "Name Mtu Network Address Ipkts Ierrs Ibytes Opkts Oerrs Obytes Coll\\n'
                           'en0 1500 <Link#4> aa:bb 1 0 1000 1 0 2048 0\\n"'})
            self.assertEqual(items['vpn.0']['label'], 'Tailscale up')
            self.assertNotIn('vpn.7', items)
            self.assertEqual(items['net']['label'], 'NET ↓- ↑- SUM ↓ - - - ↑ - - -')
        with tempfile.TemporaryDirectory() as name:
            # Volume and network-extension probes that hang are cut off like the others; VOL stays as it was
            start = time.monotonic()
            hang = 'exec perl -e \'$SIG{ALRM} = "IGNORE"; sleep 120\''
            items = self.run_sketchybar_script('sketchybar_status', {'__dir': name, **quiet, 'osascript': hang,
                                                                     'scutil': hang})
            self.assertLess(time.monotonic() - start, 60)
            self.assertNotIn('vol', items)
            # The same on a volume key: no update at all, and no error
            self.assertIsNone(self.run_sketchybar_script('sketchybar_status', {'__dir': name, **quiet, 'osascript': hang},
                                                         {'SENDER': 'volume_change'}))
        with tempfile.TemporaryDirectory() as name:
            # No writable cache (a read-only or full home): the probes still show, only uncached
            if os.geteuid() == 0:
                self.skipTest('root writes to a read-only home')
            home = Path(name, 'home')
            home.mkdir(mode=0o500)
            try:
                items = self.run_sketchybar_script('sketchybar_status', {
                    '__dir': name, **quiet, 'podman': '[ "$1" = ps ] && printf "a1\\n"',
                    'tailscale': 'echo \'"BackendState": "Running"\''}, {'HOME': str(home)},
                    stderr='Permission denied')
            finally:
                home.chmod(0o700)
            self.assertEqual(items['ctr']['label'], 'CTR 1')
            self.assertEqual(items['vpn.0']['label'], 'Tailscale up')

    def test_sketchybar_hides_ctr_at_zero(self):
        for out, shown in (('', {'drawing': 'off'}), ('a1\\n', 'CTR 1')):
            with tempfile.TemporaryDirectory() as name:
                items = self.run_sketchybar_script('sketchybar_status', {
                    '__dir': name, 'podman': f'[ "$1" = ps ] && printf "{out}"; exit 0'})
                self.assertEqual(items['ctr'] if not out else items['ctr']['label'], shown)

    def test_sketchybar_vm_field_counts_running_podman_machines(self):
        """VM N from `podman machine list`: shown only above zero, hidden without podman or when it fails, the last count
        kept when it hangs; only podman machines count (the repo provisions no other VM tool on a Mac); the toggle drops it."""
        quiet = {c: 'exit 1' for c in ('iostat', 'sysctl', 'vm_stat', 'df', 'pmset', 'osascript', 'ps', 'scutil',
                                       'route', 'ipconfig', 'networksetup', 'netstat', 'defaults',
                                       'system_profiler', 'ioreg', 'podman')}

        def machines(lines):  # the stub answers `machine list --format {{.Running}}` only, and logs each call
            return ('echo "$@" >> "$(dirname "$0")/podman.calls"; [ "$*" = "machine list --format {{.Running}}" ] &&'
                    f' printf "{lines}"; exit 0')

        def vm(podman, script='sketchybar_status', cache=None, **extra):
            with tempfile.TemporaryDirectory() as name:
                if cache is not None:
                    Path(name, '.cache/sketchybar').mkdir(parents=True)
                    Path(name, '.cache/sketchybar/vm').write_text(cache)
                    os.utime(Path(name, '.cache/sketchybar/vm'), (time.time() - 60, time.time() - 60))
                stubs = {'__dir': name, **quiet, **extra}
                if podman is not None:
                    stubs['podman'] = podman
                else:
                    del stubs['podman']
                items = self.run_sketchybar_script(script, stubs)
                calls = Path(name, 'podman.calls')
                return items['vm'], (calls.read_text().splitlines() if calls.exists() else [])
        self.assertEqual(vm(machines('false\\n'))[0], {'drawing': 'off'})  # zero
        self.assertEqual(vm(machines(''))[0], {'drawing': 'off'})  # no machine at all
        item, calls = vm(machines('true\\n'))
        self.assertEqual((item['label'], item['drawing']), ('VM 1', 'on'))  # a podman machine alone counts 1
        self.assertEqual(calls.count('machine list --format {{.Running}}'), 1)  # one call per refresh
        self.assertEqual(vm(machines('true\\ntrue\\nfalse\\n'))[0]['label'], 'VM 2')
        self.assertEqual(vm('exit 1')[0], {'drawing': 'off'})  # failing, also with output
        self.assertEqual(vm('printf "true\\n"; exit 1')[0], {'drawing': 'off'})
        self.assertEqual(vm('kill -SEGV $$')[0], {'drawing': 'off'})
        # no podman on PATH: only where no real one is on the PATH the script itself builds (Homebrew, /usr/local/bin, ~/.local/bin)
        script_path = re.search(r'^PATH=(.*)$', self.read('sketchybar_status'), re.M).group(1)
        script_path = script_path.replace('${PATH:-/usr/bin:/bin}', '/usr/bin:/bin')
        if not shutil.which('podman', path=script_path):  # never run a real one
            self.assertEqual(vm(None)[0], {'drawing': 'off'})
        # a hang is cut off and keeps the last count, or hides without one
        hang = 'exec perl -e \'$SIG{ALRM} = "IGNORE"; sleep 20\''
        start = time.monotonic()
        self.assertEqual(vm(hang, cache='3\n')[0]['label'], 'VM 3')
        self.assertEqual(vm(hang)[0], {'drawing': 'off'})
        self.assertLess(time.monotonic() - start, 30)
        # a fresh cache answers without asking again
        with tempfile.TemporaryDirectory() as name:
            Path(name, '.cache/sketchybar').mkdir(parents=True)
            Path(name, '.cache/sketchybar/vm').write_text('4\n')
            items = self.run_sketchybar_script('sketchybar_status', {'__dir': name, **quiet, 'podman': machines('true\\n')})
            self.assertEqual(items['vm']['label'], 'VM 4')
        # the toggle off: hidden and never asked (podman here only logs a call)
        item, calls = vm(machines('true\\n'), script='sketchybar_status_vm_off')
        self.assertEqual(item, {'drawing': 'off'})
        self.assertNotIn('machine list --format {{.Running}}', calls)

    def test_vm_field_is_in_the_bar_item_lists_and_off_with_its_toggle(self):
        rc = self.read('sketchybarrc')
        self.assertRegex(rc, r'(?m)^  ai vm ctr mic vol bat$')  # right to left: CTR, VM, AI left to right
        self.assertIn('--set vm drawing=off', rc)
        self.assertIn('show_vm=1', self.read('bar_status'))
        self.assertIn('show_vm=0', self.read('bar_status_vm_off'))
        self.assertIn('show_vm=1', self.read('sketchybar_status'))
        self.assertIn('show_vm=0', self.read('sketchybar_status_vm_off'))

    def test_sketchybar_status_killed_mid_probe_leaves_no_process(self):
        # The bar stopping a run (TERM to its process group) must not leave a limited command running past its bound
        quiet = {c: 'exit 1' for c in ('iostat', 'sysctl', 'vm_stat', 'df', 'pmset', 'osascript', 'ps', 'scutil',
                                       'route', 'ipconfig', 'networksetup', 'netstat', 'defaults',
                                       'system_profiler', 'ioreg')}
        with tempfile.TemporaryDirectory() as name:
            stub_dir = Path(name)
            started = stub_dir / 'podman.started'
            marker = f'podman-stub-{os.getpid()}-{stub_dir.name}'  # names only this test's process
            for command, body in {**quiet, 'podman': f'touch {started}\nexec perl -e \'sleep 20\' {marker}'}.items():
                (stub_dir / command).write_text('#!/bin/sh\n' + body + '\n')
                (stub_dir / command).chmod(0o755)
            (stub_dir / 'sketchybar').write_text('#!/bin/sh\n')
            (stub_dir / 'sketchybar').chmod(0o755)
            script = stub_dir / 'status.sh'
            script.write_text(self.read('sketchybar_status'))
            process = subprocess.Popen([SKETCHYBAR_BASH, str(script)], start_new_session=True, stderr=subprocess.DEVNULL,
                                       env=dict(os.environ, PATH=f'{stub_dir}:/usr/bin:/bin', HOME=name,
                                                SKETCHYBAR=str(stub_dir / 'sketchybar')))
            deadline = time.monotonic() + 10
            while not started.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            time.sleep(0.2)
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=10)
            time.sleep(0.5)
            left = subprocess.run(['pgrep', '-f', marker], capture_output=True, text=True).stdout.split()
            for pid in left:
                os.kill(int(pid), signal.SIGKILL)
            self.assertEqual(left, [], 'the limited podman outlived the killed run')

    def test_sketchybar_workspaces_follow_aerospace_like_i3bar_buttons(self):
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        color = {k: '0xff' + defaults[f'desktop_bar_{k}'].lstrip('#').lower()
                 for k in ('focused_ws_bg', 'active_ws_bg', 'inactive_ws_bg')}
        with tempfile.TemporaryDirectory() as name:
            stubs = {'__dir': name, 'aerospace': 'case "$*" in "list-workspaces --focused") echo 2;;'
                     ' "list-workspaces --all") printf "1\\n2\\n3\\nC\\nS\\n";;'
                     ' "list-workspaces --monitor all --visible") printf "2\\n3\\n";;'
                     ' "list-modes --current") echo "$MODE";; esac'}
            items = self.run_sketchybar_script('sketchybar_workspaces', stubs,
                                               {'AEROSPACE': str(Path(name) / 'aerospace'), 'MODE': 'resize'})
            self.assertEqual(items['ws.2']['background.color'], color['focused_ws_bg'])
            self.assertEqual(items['ws.3']['background.color'], color['active_ws_bg'])  # shown on another monitor
            for ws in ('ws.1', 'ws.C', 'ws.S'):
                self.assertEqual(items[ws]['background.color'], color['inactive_ws_bg'])
            self.assertEqual([items[f'ws.{ws}'] for ws in ('A', 'U')], [{'drawing': 'off'}] * 2)
            self.assertEqual(items['ws.4'], {'drawing': 'off'})  # no windows, not shown: gone, as in i3
            self.assertEqual(items['mode'], {'drawing': 'on', 'label': 'resize'})
            # A stale FOCUSED_WORKSPACE from an older event never wins over the live query; main mode hides
            items = self.run_sketchybar_script('sketchybar_workspaces', stubs, {
                'AEROSPACE': str(Path(name) / 'aerospace'), 'MODE': 'main', 'FOCUSED_WORKSPACE': 'S'})
            self.assertEqual(items['ws.2']['background.color'], color['focused_ws_bg'])
            self.assertEqual(items['ws.S']['background.color'], color['inactive_ws_bg'])
            self.assertEqual(items['mode'], {'drawing': 'off'})
            # The focus moving while a run queries: it starts over and paints the new one
            seen = Path(name, 'seen')
            stubs['aerospace'] = (f'[ "$*" = "list-workspaces --focused" ] || exit 0\n'
                                  f'[ -f {seen} ] && echo 3 && exit 0\ntouch {seen}; echo 2')
            items = self.run_sketchybar_script('sketchybar_workspaces', stubs, {'AEROSPACE': str(Path(name) / 'aerospace')})
            self.assertEqual(items['ws.3']['background.color'], color['focused_ws_bg'])
            self.assertEqual(items['ws.2'], {'drawing': 'off'})
            # A hung AeroSpace query, the first or a later one, is cut off after 2 s and leaves the buttons as they are
            hang = 'exec perl -e \'$SIG{ALRM} = "IGNORE"; sleep 20\''
            for hung in ('list-workspaces --focused', 'list-workspaces --all', 'list-modes --current'):
                start = time.monotonic()
                stubs['aerospace'] = f'[ "$*" = "{hung}" ] && {hang}\necho 1'
                self.assertIsNone(self.run_sketchybar_script('sketchybar_workspaces', stubs,
                                                             {'AEROSPACE': str(Path(name) / 'aerospace')}), hung)
                self.assertLess(time.monotonic() - start, 6)
            # No AeroSpace at all (not running, or not installed): every button hides, as before
            stubs['aerospace'] = 'exit 1'
            items = self.run_sketchybar_script('sketchybar_workspaces', stubs, {'AEROSPACE': str(Path(name) / 'aerospace')})
            self.assertEqual({items[f'ws.{ws}']['drawing'] for ws in (*range(1, 11), *'ACGIMNOPTUXYZ', 'S')}, {'off'})

    def test_sketchybar_workspaces_keep_the_room_when_the_paint_hangs(self):
        with tempfile.TemporaryDirectory() as name:
            stub = Path(name)
            for command, body in {'aerospace': 'case "$*" in "list-workspaces --focused") echo 1;; "list-workspaces --all") echo 1;;'
                                  ' "list-workspaces --monitor all --visible") echo 1;; "list-modes --current") echo main;; esac',
                                  'sketchybar': 'case "$*" in *--query*) echo \'{"w": 500}\';; *) exec perl -e \'sleep 20\';; esac'}.items():
                (stub / command).write_text('#!/bin/sh\n' + body + '\n')
                (stub / command).chmod(0o755)
            cache = stub / '.cache/sketchybar'
            cache.mkdir(parents=True)
            (cache / 'room').write_text('1400000\n')
            script = stub / 'workspaces.sh'
            script.write_text(re.sub(r'^(PATH=\$\{PATH:-/usr/bin:/bin\}):.*$', r'\1', self.read('sketchybar_workspaces'), flags=re.M))
            started = time.monotonic()
            result = subprocess.run([SKETCHYBAR_BASH, str(script)], capture_output=True, text=True, timeout=30,
                                    env={**os.environ, 'PATH': f'{stub}:{clean_system_path()}', 'HOME': name,
                                         'SKETCHYBAR': str(stub / 'sketchybar'), 'AEROSPACE': str(stub / 'aerospace'),
                                         'limit_seconds': '1'})
            self.assertLess(time.monotonic() - started, 10)
            self.assertEqual(result.returncode, 0, result.stderr)
            # the display is narrower than the room kept, so a published figure would differ: it stays
            self.assertEqual((cache / 'room').read_text(), '1400000\n')

    FIT_FIELDS = {  # item: the clear text, then the text at the last level
        'cpu': ('CPU 05%', '05'), 'temp': ('CPU 57°C GPU 42°C SSD 31°C SOC 50°C', '57/42/31/50'), 'gpu': ('GPU 7%', '7'), 'pwr': ('PWR 14W', '14W'),
        'fan': ('FAN 20%', '20'), 'load': ('LOAD 1.20 1.10 1.00', '1.20'), 'ram': ('RAM 12.3/16', '12.3/16'),
        'disk.0': ('/ 488.3/931.5G', '/ 488.3/931.5'), 'disk.1': ('/data 812.0M/1.8T', '/data 812.0M/1.8T'),
        'bat': ('BAT ⚡85% 1:30', '⚡85 1:30'), 'vol': ('VOL muted', 'off'), 'mic': ('MIC on', 'on'), 'ctr': ('CTR 3', '3'),
        'vm': ('VM 1', '1'), 'ai': ('Claude 5 Codex 1', '5/1/0'), 'vpn.0': ('CORP down', 'CORP down'),
        'net': ('NET ↓6K ↑3K SUM ↓ 54M 310M 1.2G ↑ 2.1M 9.0M 40M', '↓6 ↑3'), 'wifi': ('WIFI 85%', '85'), 'eth': ('ETH 10.0.0.2', 'ETH 10.0.0.2'),
        'time': ('Tue 29 Dec 16:42', 'Tue 29 Dec 16:42'),
    }

    def test_sketchybar_net_totals_count_back_one_five_and_fifteen_minutes(self):
        mib = 2**20
        with tempfile.TemporaryDirectory() as name:
            cache = Path(name, '.cache/sketchybar')
            cache.mkdir(parents=True)
            now = int(time.time() * 1000)
            # ages in seconds and the MiB received by then: the closest sample at least a window old counts; one over
            # 30 s older than its window (the 5 min one here) does not; another interface's does not, nor one from before the counters restarted (the 9999)
            rows = [(920, 'en0', 9999), (910, 'en0', 0), (400, 'en0', 100), (400, 'en7', 1), (70, 'en0', 700),
                    (65, 'en0', 800), (20, 'en0', 900)]
            (cache / 'netsum').write_text(''.join(f'{now - age * 1000} {dev} {rx * mib} 0\n' for age, dev, rx in rows))
            stubs = {'__dir': name, 'route': 'echo "  interface: en0"',
                     'netstat': 'echo "en0 1500 <Link#4> aa:bb 1 0 $RX 1 0 0 0"', 'ipconfig': 'echo 10.0.0.5',
                     'networksetup': 'printf "Hardware Port: Wi-Fi\\nDevice: en0\\n"'}
            items = self.run_sketchybar_script('sketchybar_status', stubs, {'RX': str(2000 * mib)})
            self.assertIn('label', items['net'], items)
            self.assertTrue(items['net']['label'].endswith(' SUM ↓ 1.1G - 1.9G ↑ 0.0M - 0.0M'), items['net']['label'])
            kept = (cache / 'netsum').read_text().splitlines()
            self.assertEqual([line.split()[2] for line in kept], [str(v * mib) for v in (0, 100, 700, 800, 900, 2000)])

    def test_sketchybar_sensor_fields_come_from_one_macmon_sample(self):
        sample = ('{"all_power":9.1,"fans":[{"max_rpm":4900,"name":"fan0","rpm":1003}],"gpu_active_ratio":0.0712,'
                  '"sys_power":14.6,"temp":{"cpu_temp_avg":101.4,"gpu_temp_avg":null}}')
        with tempfile.TemporaryDirectory() as name:
            stubs = {'__dir': name, 'macmon': f"echo '{sample}'"}
            items = self.run_sketchybar_script('sketchybar_status', stubs)
            self.assertEqual([items[i]['label'] for i in ('temp', 'gpu', 'pwr', 'fan')],
                             ['101°C', 'GPU 7%', 'PWR 14W', 'FAN 20%'])
            defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
            red = '0xff' + defaults['desktop_alacritty_color_normal_red'].lstrip('#').lower()
            self.assertEqual(items['temp']['label.color'], red)
            stubs['mac-temps'] = 'echo gpu 42; echo ssd 31; echo soc 50'
            items = self.run_sketchybar_script('sketchybar_status', stubs)
            self.assertEqual(items['temp']['label'], 'CPU 101°C GPU 42°C SSD 31°C SOC 50°C')
            stubs['mac-temps'] = 'echo ssd 31'  # the GPU powered down
            items = self.run_sketchybar_script('sketchybar_status', stubs)
            self.assertEqual(items['temp']['label'], 'CPU 101°C SSD 31°C')
            with tempfile.TemporaryDirectory() as fresh:  # a hung reader: the field is not touched
                hung = {**stubs, '__dir': fresh, 'mac-temps': 'sleep 9'}
                self.assertNotIn('temp', self.run_sketchybar_script('sketchybar_status', hung))
            del stubs['mac-temps']
            Path(name, 'mac-temps').unlink(missing_ok=True)
            stubs['macmon'] = """echo '{"gpu_active_ratio":1.0,"sys_power":0.0,"temp":{"cpu_temp_avg":40.1}}'"""
            items = self.run_sketchybar_script('sketchybar_status', stubs)
            self.assertEqual((items['temp']['label'], items['gpu']['label']), (' 40°C', 'GPU 100%'))
            self.assertNotEqual(items['temp']['label.color'], red)
            self.assertEqual([items['pwr'], items['fan']], [{'drawing': 'off'}] * 2)
            for fan in ('{"rpm":1003}', '{"max_rpm":0,"rpm":1003}'):  # no top speed to take a share of
                stubs['macmon'] = f"""echo '{{"fans":[{fan}],"sys_power":1.0}}'"""
                self.assertEqual(self.run_sketchybar_script('sketchybar_status', stubs)['fan'], {'drawing': 'off'}, fan)
            stubs['macmon'] = 'exit 1'
            items = self.run_sketchybar_script('sketchybar_status', stubs)
            self.assertEqual([items[i] for i in ('temp', 'gpu', 'pwr', 'fan')], [{'drawing': 'off'}] * 4)

    def test_sketchybar_notch_overflow_keeps_alerts_and_all_readings_accessible(self):
        with tempfile.TemporaryDirectory() as name:
            cache = Path(name, '.cache/sketchybar')
            cache.mkdir(parents=True)
            (cache / 'fields').write_text(''.join(f'{item}\ton\t0xffcdd6f4\t{clear}\n'
                                                  for item, (clear, _) in self.FIT_FIELDS.items())
                                          + 'upd\ton\t0xfff9e2af\tUpdate available\n')
            (cache / 'room').write_text('651000\n')
            items = self.run_sketchybar_script('sketchybar_status', {'__dir': name}, {'SENDER': 'refit'})
            shown = {k: v for k, v in items.items() if v['drawing'] == 'on' and not k.startswith('more.')}
            width = sum(int(v.get('label.width', len(v['label'].replace('⚡', 'vv')) * 7.826 + 13)) + 1
                        for v in shown.values())
            self.assertLessEqual(width, 651)
            self.assertTrue({'upd', 'time', 'vpn.0', 'more'} <= shown.keys())
            for item, (clear, _) in self.FIT_FIELDS.items():
                if item not in shown:
                    self.assertEqual(items['more.' + item]['label'], clear)
                    self.assertEqual(items['more.' + item]['drawing'], 'on')
            (cache / 'room').write_text('4000000\n')
            wide = self.run_sketchybar_script('sketchybar_status', {'__dir': name}, {'SENDER': 'refit'})
            self.assertEqual(wide['more'], {'drawing': 'off', 'popup.drawing': 'off'})
            self.assertEqual({k for k, v in wide.items() if v['drawing'] == 'on'}, {*self.FIT_FIELDS, 'upd'})

    def test_sketchybar_fields_shorten_a_level_at_a_time_to_fit(self):
        with tempfile.TemporaryDirectory() as name:
            cache = Path(name, '.cache/sketchybar')
            cache.mkdir(parents=True)
            (cache / 'fields').write_text(''.join(f'{item}\ton\t0xffcdd6f4\t{clear}\n'
                                                  for item, (clear, _) in self.FIT_FIELDS.items())
                                          + 'upd\toff\t0xffcdd6f4\t\n')

            def refit(room):
                (cache / 'room').write_text(f'{room * 1000}\n')
                items = self.run_sketchybar_script('sketchybar_status', {'__dir': name}, {'SENDER': 'refit'})
                level = int((cache / 'level').read_text()) if (cache / 'level').exists() else 0
                return level, items

            self.assertEqual(refit(4000), (0, None))  # all fits as it is: nothing to send again
            levels, totals = [], []
            for room in range(2700, 500, -10):
                level, items = refit(room)
                if items is None:
                    continue
                labels = {item: v['label'] for item, v in items.items() if v['drawing'] == 'on'}
                width = sum(int(v.get('label.width', len(v['label'].replace('⚡', 'vv')) * 7.826 + 13)) + 1
                            for item, v in items.items() if item in labels and not item.startswith('more.'))
                self.assertLessEqual(width, room)
                if level == 8:
                    self.assertIn('more', labels)
                    continue
                self.assertEqual(set(labels), set(self.FIT_FIELDS))
                self.assertEqual(items['upd'], {'drawing': 'off'})
                levels.append(level)
                totals.append(labels)
            self.assertEqual(levels, [1, 2, 3, 4, 5, 6, 7])
            self.assertEqual(totals[0]['ai'], 'CLD 5 CDX 1')
            self.assertEqual(totals[0]['net'], self.FIT_FIELDS['net'][0])  # the totals stay through the levels
            self.assertEqual(totals[1]['net'], 'NET ↓6 ↑3 SUM ↓ 54M 310M 1.2G ↑ 2.1M 9.0M 40M')
            self.assertEqual(totals[5]['net'], '↓6 ↑3 SUM ↓ 54M 310M 1.2G ↑ 2.1M 9.0M 40M')
            self.assertEqual(totals[4]['load'], '1.20 1.10 1.00')  # all three load averages until the last level
            self.assertEqual(totals[6], {item: last for item, (_, last) in self.FIT_FIELDS.items()})  # then they go
            level, items = refit(4000)  # room again: back to the clear forms
            self.assertEqual(level, 0)
            self.assertEqual({item: v['label'] for item, v in items.items() if v['drawing'] == 'on'},
                             {item: clear for item, (clear, _) in self.FIT_FIELDS.items()})

    def sketchybar_shown(self, item, shown, level=0):
        """The text measure() makes of each (second, label) shown in turn."""
        script = self.read('sketchybar_status')
        functions = ''.join(script[script.index(f'{f}() {{'):script.index('\n}\n', script.index(f'{f}() {{')) + 3]
                            for f in ('agents_count', 'shrink', 'measure'))
        run = 'cw=1000\n' + functions + ('item=$1 level=$2; shift 2\nwhile (($#)); do sec=$1; '
                                         'measure "$item" "$level" "$2"; echo "$((w - 13))|$s"; shift 2; done\n')
        args = [str(x) for pair in shown for x in pair]
        out = subprocess.run([SKETCHYBAR_BASH, '-uc', run, 'bash', item, str(level), *args], capture_output=True,
                             text=True, check=True)
        self.assertEqual(out.stderr, '')
        texts = []
        for line in out.stdout.splitlines():
            width, text = line.split('|')
            self.assertEqual(int(width), len(text) + text.count('⚡'), text)  # the width sent is the text's
            texts.append(text)
        return texts

    def test_sketchybar_words_hold_the_widest_of_the_last_300_seconds(self):
        for item, shown, texts in (
                # nothing reserved for what was not shown; grows at once; 300 s later the room goes
                ('gpu', ((1000, 'GPU 7%'), (1002, 'GPU 100%'), (1004, 'GPU 7%'), (1301, 'GPU 7%'), (1302, 'GPU 7%')),
                 ['GPU 7%', 'GPU 100%', 'GPU   7%', 'GPU   7%', 'GPU 7%']),
                # exactly the widest of that time, each width by its own age
                ('gpu', ((1000, 'GPU 100%'), (1200, 'GPU 12%'), (1300, 'GPU 7%'), (1499, 'GPU 7%'), (1500, 'GPU 7%')),
                 ['GPU 100%', 'GPU  12%', 'GPU  7%', 'GPU  7%', 'GPU 7%']),
                # needing the width again starts the wait over
                ('gpu', ((1000, 'GPU 10%'), (1200, 'GPU 10%'), (1400, 'GPU 7%'), (1500, 'GPU 7%')),
                 ['GPU 10%', 'GPU 10%', 'GPU  7%', 'GPU 7%']),
                ('gpu', ((1000, 'GPU 100%'), (1299, 'GPU 10%'), (1300, 'GPU 7%')), ['GPU 100%', 'GPU  10%', 'GPU  7%']),
                # a clock set back drops the room, instead of keeping it until the old time comes round
                ('gpu', ((9000, 'GPU 10%'), (1000, 'GPU 7%')), ['GPU 10%', 'GPU 7%']),
                # an agent provider that is gone takes no room
                ('ai', ((1000, 'Claude 12'), (1002, 'Claude 12 Codex 1'), (1004, 'Claude 9')),
                 ['Claude 12', 'Claude 12 Codex 1', 'Claude  9']),
                # nor does another word get its room: values go by the name before them
                ('ai', ((1000, 'Claude 12 Codex 1'), (1002, 'Codex 2 Gemini 1'), (1004, 'AI 0')),
                 ['Claude 12 Codex 1', 'Codex 2 Gemini 1', 'AI 0']),
                ('vpn.nc.0', ((1000, 'Work VPN 2 up, Long Name up'), (1002, 'B up'), (1004, 'C 3 up')),
                 ['Work VPN 2 up, Long Name up', 'B up', 'C 3 up']),
                # the clock has no label.width: as written, no pad as it gets shorter
                ('time', ((1000, 'Jan  5 12:59'), (1002, 'Jan  5 1:00')), ['Jan  5 12:59', 'Jan  5 1:00']),
                ('vpn.0', ((1000, 'Mullvad missing'), (1002, 'Mullvad up')), ['Mullvad missing', 'Mullvad      up']),
                ('bat', ((1000, 'BAT 85% 11:30 9W'), (1002, 'BAT 85% 9W')), ['BAT 85% 11:30 9W', 'BAT 85% 9W']),
                ('bat', ((1000, 'BAT ⚡100% 1:30'), (1002, 'BAT 99% 12:30 9W')), ['BAT ⚡100% 1:30', 'BAT    99% 12:30 9W']),
                # as typed: no pathname expansion
                ('disk.0', ((1000, '/* 9.5/931.5G'),), ['/* 9.5/931.5G'])):
            self.assertEqual(self.sketchybar_shown(item, shown), texts, shown)

    def test_sketchybar_ticking_values_do_not_move_their_neighbours(self):
        net = ('NET ↓999K ↑9.9M SUM ↓ 1.6M 500M 14M ↑ 3.0M 7.5M 16M', 'NET ↓0K ↑16K SUM ↓ 17M 5.1M 14M ↑ 3.0M 7.6M 16M',
               'NET ↓1.0M ↑2.0M SUM ↓ 1.7M 5.1M 14M ↑ 3.0M 7.6M 16M')
        for level in range(8):  # the shortened texts drop units: each level keeps widths of its own
            texts = self.sketchybar_shown('net', [(1000, label) for label in net], level)
            self.assertEqual({len(t) for t in texts}, {len(texts[0])}, texts)

    def test_sketchybar_level_waits_like_the_widths_before_it_goes_back(self):
        with tempfile.TemporaryDirectory() as name:
            cache = Path(name, '.cache/sketchybar')
            cache.mkdir(parents=True)

            def level(label, quiet=0):
                if quiet:
                    (cache / 'widths').write_text(re.sub(r'@(\d+)', lambda m: f'@{int(m[1]) - quiet}',
                                                         (cache / 'widths').read_text()))
                (cache / 'fields').write_text(f'ai\ton\t0xffcdd6f4\t{label}\n')
                self.run_sketchybar_script('sketchybar_status', {'__dir': name}, {'SENDER': 'refit'})
                return int((cache / 'level').read_text()) if (cache / 'level').exists() else 0

            (cache / 'widths').write_text('held_ai_0_Claude_1 x\nPATH 1@2\nheld_ai_0_Claude_1 40@\n\n')  # a damaged cache is ignored
            (cache / 'room').write_text('80000\n')  # "Claude 5" takes 77 points, "Claude 10" 85, "CLD 10" 61
            self.assertEqual([level(x) for x in ('Claude 5', 'Claude 10', 'Claude 5')], [0, 1, 1])
            self.assertEqual(level('Claude 5', quiet=300), 0)

    def test_sketchybar_fit_keeps_the_level_without_a_room_and_ignores_stale_fields(self):
        with tempfile.TemporaryDirectory() as name:
            cache = Path(name, '.cache/sketchybar')
            cache.mkdir(parents=True)
            fields = 'ai\ton\t0xffcdd6f4\tAI 0\ntz.7\ton\t0xffcdd6f4\t' + 'x' * 200 + '\n'
            (cache / 'fields').write_text(fields)
            (cache / 'room').write_text('300000\n')  # AI 0 fits as it is; the stale tz.7 would not
            (cache / 'level').write_text('6\n')
            items = self.run_sketchybar_script('sketchybar_status', {'__dir': name}, {'SENDER': 'refit'})
            self.assertEqual(items, {'ai': {'label': 'AI 0', 'label.color': '0xffcdd6f4', 'drawing': 'on',
                                            'label.width': '45'}})  # its own four characters
            self.assertEqual((cache / 'fields').read_text(), fields)  # nothing new: not rewritten
            (cache / 'room').write_text('')  # caught mid-write, or not measured yet
            self.assertIsNone(self.run_sketchybar_script('sketchybar_status', {'__dir': name}, {'SENDER': 'refit'}))
            self.assertEqual((cache / 'level').read_text(), '0\n')

    def test_sketchybar_refit_retries_a_failed_level_change(self):
        with tempfile.TemporaryDirectory() as name:
            cache = Path(name, '.cache/sketchybar')
            cache.mkdir(parents=True)
            (cache / 'fields').write_text('cpu\ton\t0xffcdd6f4\tCPU 05%\nvol\ton\t0xffcdd6f4\tVOL 40%\n')
            (cache / 'room').write_text('100000\n')
            env = {'SENDER': 'refit'}
            self.run_sketchybar_script('sketchybar_status', {'__dir': name}, {**env, 'SKETCHYBAR': '/usr/bin/false'})
            items = self.run_sketchybar_script('sketchybar_status', {'__dir': name}, env)
            self.assertEqual(set(items), {'cpu', 'vol'})
            self.assertIsNone(self.run_sketchybar_script('sketchybar_status', {'__dir': name}, env))

    def test_sketchybar_run_that_changes_the_level_sends_every_field_again(self):
        with tempfile.TemporaryDirectory() as name:
            cache = Path(name, '.cache/sketchybar')
            cache.mkdir(parents=True)
            (cache / 'fields').write_text('cpu\ton\t0xffcdd6f4\tCPU 05%\nvol\ton\t0xffcdd6f4\tVOL 40%\n')
            (cache / 'room').write_text('120000\n')  # enough for 05, off, off, less than the clear forms take
            (cache / 'lock').write_text('')  # a killed run's: taken over once old
            os.utime(cache / 'lock', (time.time() - 60,) * 2)
            stubs = {'__dir': name, 'osascript': 'echo "70|true|0"'}
            items = self.run_sketchybar_script('sketchybar_status', stubs, {'SENDER': 'volume_change'})
            self.assertEqual({item: v['label'] for item, v in items.items() if v['drawing'] == 'on'},
                             {'cpu': '05', 'vol': 'off', 'mic': 'off'})
            self.assertIn('VOL muted', (cache / 'fields').read_text())  # kept in its clear form
            self.assertFalse((cache / 'lock').exists())
            # held by a live run: this one goes on without it, and leaves it
            (cache / 'lock').write_text('')
            os.utime(cache / 'lock', (time.time() + 60,) * 2)
            self.run_sketchybar_script('sketchybar_status', stubs, {'SENDER': 'volume_change'})
            self.assertTrue((cache / 'lock').exists())

    def test_sketchybar_workspaces_measure_the_room_left_on_the_narrowest_display(self):
        with tempfile.TemporaryDirectory() as name:
            query = Path(name, 'bar-query')
            query.write_text('#!/bin/sh\n[ "$1" = --query ] && printf \'"w":2560.0000,\\n "w": 1470.0000,\\n\'\nexit 0\n')  # a paint exits 0, as sketchybar does
            query.chmod(0o755)
            ten = '\\n'.join(map(str, range(1, 11)))
            stubs = {'__dir': name, 'aerospace': f'case "$*" in *--all) printf "{ten}\\n";; *) echo main;; esac',
                     'osascript': 'echo'}  # no display has a notch
            env = {'AEROSPACE': str(Path(name, 'aerospace')), 'SKETCHYBAR': str(query)}
            self.run_sketchybar_script('sketchybar_workspaces', stubs, env)
            # 1470 less 16 of padding and gap, less nine one-digit buttons and "10" (7.826 a character, 12 a button)
            self.assertEqual(Path(name, '.cache/sketchybar/room').read_text(), f'{1470000 - 16000 - 11 * 7826 - 10 * 12000}\n')
            refits = Path(name, 'refits')
            Path(name, 'status.sh').write_text(f'#!/bin/sh\necho "$SENDER" >> {refits}\n')
            Path(name, 'status.sh').chmod(0o755)
            stubs['aerospace'] = f'case "$*" in *--all) printf "{ten}\\n";; *current) echo resize;; *) echo 1;; esac'
            self.run_sketchybar_script('sketchybar_workspaces', stubs, env)
            self.assertEqual(Path(name, '.cache/sketchybar/room').read_text(),
                             f'{1470000 - 16000 - 11 * 7826 - 10 * 12000 - 6 * 7826 - 16000}\n')
            self.run_sketchybar_script('sketchybar_workspaces', stubs, env)  # the same room: no second refit
            self.assertEqual(refits.read_text(), 'refit\n')

    def test_sketchybar_workspaces_keep_the_fields_right_of_a_camera_notch(self):
        with tempfile.TemporaryDirectory() as name:
            query = Path(name, 'bar-query')
            displays = Path(name, 'displays')
            query.write_text(f'#!/bin/sh\n[ "$1" = --query ] && cat {displays}\nexit 0\n')
            query.chmod(0o755)
            stubs = {'__dir': name, 'aerospace': 'case "$*" in *current) echo main;; *) echo 1;; esac'}
            env = {'AEROSPACE': str(Path(name, 'aerospace')), 'SKETCHYBAR': str(query)}
            room, asked = Path(name, '.cache/sketchybar/room'), Path(name, 'asked')
            unnotched = 1512000 - 16000 - 7826 - 12000
            # (the displays, osascript: the narrowest area right of a notch in points), the room in thousandths of a
            # point, and whether AppKit is asked
            for display, osascript, want, asks in (
                    (1, 'echo 663', 663000 - 12000, True),  # less the right padding and the gap, not the buttons
                    (1, 'echo 999', 663000 - 12000, False),  # the same displays: the cached width
                    (2, 'echo', unnotched, True),  # no notch on any display
                    (2, 'echo 663', unnotched, False),  # which is cached too
                    (3, 'exit 1', unnotched, True),  # not answered: the last figure stays
                    (3, 'echo 1500', unnotched, True),  # nor cached; the narrowest display leaves less than the notch
                    (4, 'echo 5', 0, True)):
                with self.subTest(display=display, osascript=osascript):
                    displays.write_text(f'"id": {display},\n"w": 2560.0000,\n "w": 1512.0000,\n')
                    asked.write_text('')
                    self.run_sketchybar_script('sketchybar_workspaces',
                                               {**stubs, 'osascript': f'echo >> {asked}; {osascript}'}, env)
                    self.assertEqual(room.read_text(), f'{want}\n')
                    self.assertEqual(bool(asked.read_text()), asks)

    def test_aerospace_keeps_room_for_the_bar_only_once_it_is_built(self):
        import tomllib
        built, unbuilt = (tomllib.loads(self.read(n)) for n in ('aerospace_bar', 'aerospace_bar_unbuilt'))
        self.assertEqual(built['gaps']['outer']['top'], 22)  # desktop_macos_bar_height
        # the bar is as tall as the room AeroSpace keeps, and its item boxes leave 3 points above and below
        rc = self.read('sketchybarrc')
        self.assertIn(' height=22 ', rc)
        self.assertIn('background.height=16 ', rc)
        self.assertRegex(built['on-mode-changed'][0], r'^exec-and-forget /\S+/\.local/bin/sketchybar --trigger aerospace_mode_change$')
        self.assertEqual(built['exec-on-workspace-change'][1:], ['--trigger', 'aerospace_workspace_change'])
        self.assertEqual(unbuilt['gaps']['outer']['top'], 0)  # no empty strip while the menu bar still shows
        self.assertNotIn('exec-on-workspace-change', unbuilt)

    def test_aerospace_binds_digits_then_letters_and_the_bar_lists_them_in_order(self):
        import tomllib
        bindings = tomllib.loads(self.read('aerospace_bar'))['mode']['main']['binding']
        source = (ROOT / 'roles/desktop/files/agent-layout.py').read_text()
        letters = re.search(r'^LETTERS = "([A-Z]+)"', source, re.M).group(1)
        for key, ws in [(str(n % 10), str(n)) for n in range(1, 11)] + [(c.lower(), c) for c in letters]:
            self.assertEqual(bindings[f'alt-{key}'], f'workspace {ws}')
            self.assertEqual(bindings[f'alt-shift-{key}'], f'move-node-to-workspace {ws}')
        items = re.findall(r'--add item ws\.(\S+) left', self.read('sketchybarrc'))
        self.assertEqual(items, [*map(str, range(1, 11)), *letters, 'S'])

    def test_aerospace_focus_follows_the_mouse_like_sway_unless_turned_off(self):
        import tomllib
        self.assertIs(tomllib.loads(self.read('aerospace_bar'))['focus-follows-mouse']['enabled'], True)
        self.assertIs(tomllib.loads(self.read('aerospace_no_ffm'))['focus-follows-mouse']['enabled'], False)

    def test_aerospace_native_fullscreen_guard_runs_on_focus_change_with_focus_follows_mouse(self):
        import tomllib
        guard = r"^exec-and-forget '?/\S+/\.local/bin/aerospace-ffm-guard'? --aerospace '?/\S+/\.local/bin/aerospace'?$"
        both = tomllib.loads(self.read('aerospace_bar'))['on-focus-changed']
        self.assertEqual(len(both), 2)
        self.assertRegex(both[0], r'^exec-and-forget /\S+/\.local/bin/sketchybar --trigger aerospace_workspace_change$')
        self.assertRegex(both[1], guard)
        only = tomllib.loads(self.read('aerospace_guard_only'))['on-focus-changed']
        self.assertEqual(len(only), 1)
        self.assertRegex(only[0], guard)
        for name in ('aerospace_no_ffm', 'aerospace_no_guard'):
            hooks = tomllib.loads(self.read(name)).get('on-focus-changed', [])
            self.assertFalse([h for h in hooks if 'ffm-guard' in h], name)
        self.assertEqual(len(tomllib.loads(self.read('aerospace_no_guard'))['on-focus-changed']), 1)
        self.assertNotIn('on-focus-changed', tomllib.loads(self.read('aerospace_no_ffm')))

    def test_sketchybarrc_adds_status_fields_in_the_i3status_order(self):
        calls = self.run_sketchybarrc('sketchybarrc')
        right = re.findall(r'--add item (\S+) right', calls)
        # added right to left, so reversed they read left to right as on Linux
        self.assertEqual(right[::-1], ['status', 'upd', 'cpu', 'temp', 'gpu', 'pwr', 'fan', 'load', 'ram', 'disk.0', 'disk.1', 'disk.2',
                                       'bat', 'vol', 'mic', 'ctr', 'vm', 'ai', 'vpn.0', 'vpn.1', 'vpn.2',
                                       'vpn.nc.0', 'vpn.nc.1', 'vpn.nc.2', 'vpn.nc.3', 'net', 'eth',
                                       'wifi', 'time', 'more'])
        self.assertIn('--add item more.cpu popup.more', calls)
        self.assertEqual(re.findall(r'--add item (ws\.\S+) left', calls),
                         [f'ws.{w}' for w in [*range(1, 11), *'ACGIMNOPTUXYZ', 'S']])

    def test_wm_title_bars_on_every_window_unless_turned_off(self):
        """desktop_wm_titlebars (default true): normal borders keep a title bar on a lone or split window; false: pixel."""
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        self.assertIs(defaults['desktop_wm_titlebars'], True)
        for wm in ('sway', 'i3'):
            for name, style in ((wm, 'normal'), (wm + '_pixel', 'pixel')):
                with self.subTest(config=name):
                    lines = self.read(name).splitlines()
                    self.assertEqual([line for line in lines if re.match(r'default(_floating)?_border ', line)],
                                     [f'default_border {style} 1', f'default_floating_border {style} 1'])
                    # no per-window rule takes the title bar away again
                    self.assertEqual([line for line in lines if re.search(r'\bborder (pixel|none)\b', line)], [])
        if shutil.which('sway'):
            for name in ('sway', 'sway_pixel'):
                with self.subTest(validate=name), tempfile.TemporaryDirectory() as runtime:
                    result = subprocess.run(['sway', '-C', '-c', str(self.out / name)], capture_output=True, text=True,
                                            timeout=30, env=dict(os.environ, XDG_RUNTIME_DIR=runtime,
                                                                 WLR_BACKENDS='headless', WLR_RENDERER='pixman'))
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which('zsh'), 'zsh not installed')
    def test_zsh_saves_history_into_a_directory_it_may_have_to_create(self):
        history = self.read('zshrc').split('HISTFILE=', 1)[1].split('HISTSIZE=', 1)[0]
        with tempfile.TemporaryDirectory() as home:
            state = Path(home) / 'other-state'
            state.mkdir()
            subprocess.run(['zsh', '-fic', 'HISTFILE=' + history + 'HISTSIZE=10 SAVEHIST=10; print -s after; '
                            'fc -A "$HISTFILE"'], env=dict(os.environ, HOME=home, XDG_STATE_HOME=str(state)), check=True)
            self.assertEqual((state / 'zsh/history').read_text().splitlines(), ['after'])

    def test_tmux_passes_the_pane_title_to_the_terminal(self):
        """The window title bar shows the active pane's title: Claude Code's session name, or zsh's directory or command."""
        tmux = self.read('tmux').splitlines()
        self.assertIn('set -g set-titles on', tmux)
        self.assertIn('set -g set-titles-string "#{pane_title}"', tmux)
        zshrc = self.read('zshrc')
        block = re.search(r'^if \[\[ -n "\$\{TMUX:-\}" \]\] .*?^fi$', zshrc, re.M | re.S)
        self.assertIsNotNone(block, 'zshrc sets the tmux pane title')
        if not (shutil.which('tmux') and shutil.which('zsh')):
            self.skipTest('tmux or zsh not installed')
        with tempfile.TemporaryDirectory() as name:
            work = Path(name)
            (work / 'tmux.conf').write_text(self.read('tmux'))
            # oh-my-zsh's title stands in for the real one (not installed here): screen's escape, which tmux ignores
            (work / 'title.zsh').write_text(
                'title() { print -Pn "\\ek${1:q}\\e\\\\"; }\n' + block.group(0) + '\n'
                'cd / && title "%15<..<%~%<<" "%~"\nprint -n ready > ready\nsleep 30\n')
            # a socket inside the temporary folder: tmux leaves a -L socket in /tmp/tmux-UID behind after kill-server on macOS
            server = ['tmux', '-S', str(work / 'tmux.sock'), '-f', str(work / 'tmux.conf')]
            env = {k: v for k, v in os.environ.items() if k != 'TMUX'}
            subprocess.run(server + ['new-session', '-d', '-c', name, f'zsh -f {work / "title.zsh"}'],
                           check=True, env=env, timeout=30)
            try:
                for _ in range(100):
                    if (work / 'ready').exists():
                        break
                    time.sleep(0.1)
                title = subprocess.run(server + ['display-message', '-p', '#{set-titles} #{pane_title}'],
                                       capture_output=True, text=True, check=True, env=env, timeout=30).stdout
                self.assertEqual(title.strip(), '1 /')
            finally:
                subprocess.run(server + ['kill-server'], capture_output=True, env=env, timeout=30)

    def test_mako_wifi_notice_expires(self):
        # NetworkManager Applet's "Connection Established" asks for no timeout; mako never expires such a notice by default
        section = '[desktop-entry=org.freedesktop.network-manager-applet]\n'
        for name, ms in (('mako', 5000), ('mako_timeout', 8000)):
            conf = self.read(name)
            self.assertIn(section + f'default-timeout={ms}\nignore-timeout=1\n', conf)
            self.assertEqual(conf.count('['), 1, 'only the Wi-Fi notice is scoped: other apps keep their timeouts')
        self.assertIn('mako.config.j2', (ROOT / 'roles/desktop/tasks/main.yml').read_text())

    def test_sway_lock_and_idle_policy(self):
        sway = self.read('sway')
        for line in ('for_window [app_id=".*"] inhibit_idle fullscreen', 'for_window [class=".*"] inhibit_idle fullscreen'):
            self.assertIn(line + '\n', sway)
        self.assertIn('ignore-empty-password\n', self.read('swaylock'))
        if shutil.which('sway'):
            # sway 1.9 (Ubuntu 24.04) opens a seat even for -C; the headless backend needs none.
            with tempfile.TemporaryDirectory() as runtime:
                result = subprocess.run(['sway', '-C', '-c', str(self.out / 'sway')], capture_output=True, text=True,
                                        timeout=30, env=dict(os.environ, XDG_RUNTIME_DIR=runtime,
                                                             WLR_BACKENDS='headless', WLR_RENDERER='pixman'))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_colors_ram_by_memory_pressure(self):
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        yellow, red = (defaults[f'desktop_alacritty_color_normal_{c}'] for c in ('yellow', 'red'))
        for avg10, color in (('0.00', None), ('7.31', yellow), ('25.00', red)):
            with tempfile.TemporaryDirectory() as name:
                stubs = Path(name)

                def stub(command, body):
                    (stubs / command).write_text('#!/bin/sh\n' + body + '\n')
                    (stubs / command).chmod(0o755)
                stub('i3status', 'printf \'{"version":1}\\n[\\n[{"name":"memory","markup":"none","full_text":"RAM 13.9 GiB/61.4 GiB"},'
                                 '{"name":"wireless","full_text":"WIFI"}]\\n\'')
                for quiet in ['nmcli', 'tailscale', 'rpm', 'virsh', 'podman', 'ps', 'wpctl']:
                    stub(quiet, 'exit 1')
                psi = stubs / 'psi'
                psi.write_text(f'some avg10={avg10} avg60=1.00 avg300=0.50 total=1\nfull avg10=0.00 avg60=0 avg300=0 total=0\n')
                script = stubs / 'bar-status'
                script.write_text(self.read('bar_status'))
                result = subprocess.run(['bash', str(script)], capture_output=True, text=True, timeout=30,
                                        env=dict(os.environ, PATH=f'{stubs}:/usr/bin:/bin', HOME=name, BAR_PSI_MEMORY=str(psi)))
                blocks = json.loads(result.stdout.splitlines()[-1])
                ram = next(b for b in blocks if b['name'] == 'memory')
                self.assertEqual((ram['full_text'], ram.get('color')), ('RAM 13.9/61', color), avg10)
                self.assertFalse(any(b['name'] == 'stall' for b in blocks))  # one field: no separate stall

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_shows_the_microphone_state_after_volume(self):
        for wpctl, expect in [('Volume: 0.40 [MUTED]', '"name":"mic","full_text":"MIC muted"'),
                              ('Volume: 0.40', '"name":"mic","full_text":"MIC on","color":"#f9e2af"'),  # the palette's yellow
                              (None, None)]:
            with tempfile.TemporaryDirectory() as name:
                stubs = Path(name)

                def stub(command, body):
                    (stubs / command).write_text('#!/bin/sh\n' + body + '\n')
                    (stubs / command).chmod(0o755)
                stub('i3status', 'printf \'{"version":1}\\n[\\n[{"name":"volume","full_text":"VOL 40%%"},'
                                 '{"name":"wireless","full_text":"WIFI"}]\\n\'')
                stub('wpctl', f'echo "{wpctl}"' if wpctl else 'exit 1')  # exit 1: no input device
                stub('timeout', 'while [ "$1" = -k ]; do shift 2; done; shift; exec "$@"')  # GNU timeout is not in macOS /usr/bin
                for quiet in ['nmcli', 'tailscale', 'rpm', 'virsh', 'podman', 'ps']:
                    stub(quiet, 'exit 1')
                script = stubs / 'bar-status'
                script.write_text(self.read('bar_status_sep9'))  # gaps left alone: the assertions compare neighbouring blocks
                result = subprocess.run(['bash', str(script)], capture_output=True, text=True, timeout=30,
                                        env=dict(os.environ, PATH=f'{stubs}:/usr/bin:/bin', HOME=name))
                update = result.stdout.splitlines()[-1]
                if expect:
                    self.assertIn('"full_text":"VOL 40%"},{' + expect, update)
                else:
                    self.assertNotIn('"name":"mic"', update)
                json.loads(update)  # still a valid i3bar array

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3')
    def test_bar_shows_the_owner_todo_count_first(self):
        """Owner N in yellow from ~/.cache/laptop-setup/owner-count ("N <epoch> U"), Owner ? at 0 with U unchecked,
        dimmed after 6 h, no field at 0, absent or garbled; the first field, as on the macOS bar."""
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        yellow, idle = (defaults[k] for k in ('desktop_alacritty_color_normal_yellow', 'desktop_bar_inactive_ws_text'))
        now = int(time.time())
        with tempfile.TemporaryDirectory() as name:
            stubs = Path(name)

            def stub(command, body):
                (stubs / command).write_text('#!/bin/sh\n' + body + '\n')
                (stubs / command).chmod(0o755)
            stub('i3status', 'printf \'{"version":1}\\n[\\n[{"name":"volume","full_text":"VOL 40%%"},'
                             '{"name":"wireless","full_text":"WIFI"}]\\n\'')
            for quiet in ['nmcli', 'tailscale', 'rpm', 'virsh', 'podman', 'ps', 'wpctl']:
                stub(quiet, 'exit 1')
            script = stubs / 'bar-status'
            script.write_text(self.read('bar_status'))
            count = stubs / 'owner-count'

            def run(text, fifo=False):
                count.unlink(missing_ok=True)
                if fifo:
                    os.mkfifo(count)  # a read on it would block the bar for good
                elif text is not None:
                    count.write_text(text)
                result = subprocess.run(['bash', str(script)], capture_output=True, text=True, timeout=30,
                                        env=dict(os.environ, PATH=f'{stubs}:/usr/bin:/bin', HOME=name,
                                                 BAR_OWNER_COUNT=str(count)))
                blocks = json.loads(result.stdout.splitlines()[-1])
                return blocks[0] if blocks[0]['name'] == 'owner' else None
            todo = run(f'4 {now - 60} 1\n')
            self.assertEqual((todo['full_text'], todo['color']), ('Owner 4', yellow))
            todo = run(f'2 {now - 7 * 3600} 0\n')  # no refresh for 7 h: still shown, dimmed
            self.assertEqual((todo['full_text'], todo['color']), ('Owner 2', idle))
            self.assertEqual(run(f'3 {now}\n')['color'], yellow)  # the older two-field form
            todo = run(f'0 {now} 2\n')  # nothing listed, but two checks could not tell
            self.assertEqual((todo['full_text'], todo['color']), ('Owner ?', yellow))
            for text in ('1 junk\n', f'1 0{now}\n'):  # an unreadable time counts as old
                self.assertEqual(run(text)['color'], idle)
            for text in (f'0 {now}\n', f'0 {now} 0\n', f'0 {now} x\n', f'08 {now}\n', f'1234567 {now}\n', None, 'x y\n', ''):
                with self.subTest(text=text):
                    self.assertIsNone(run(text))
            self.assertIsNone(run(None, fifo=True))  # not a regular file: no field, and the bar still prints

    def test_i3status_uses_the_palette_and_ends_with_the_clocks(self):
        conf = self.read('i3status_clocks')
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        for kind, color in (('good', 'green'), ('degraded', 'yellow'), ('bad', 'red')):
            self.assertIn(f'color_{kind} = "{defaults[f"desktop_alacritty_color_normal_{color}"]}"', conf)
        order = re.findall(r'^order \+= "([^"]+)"$', conf, re.M)
        self.assertEqual(order[-3:], ['time', 'tztime team1', 'tztime team2'])  # the clocks at the right edge
        self.assertEqual(order.index('wireless _first_'), len(order) - 4)
        self.assertRegex(conf, r'cpu_temperature 0 \{[^}]*max_threshold = 101\n')
        self.assertIn('format = "%Y-%m-%d %H:%M:%S"', conf)  # quotes and backslashes cannot break out

    @unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar script is Linux-only: /proc, bash 4.3, setsid')
    def test_bar_takes_clicks_and_puts_its_fields_before_the_network(self):
        with tempfile.TemporaryDirectory() as name:
            stubs = Path(name)
            log = stubs / 'log'

            def stub(command, body):
                (stubs / command).write_text('#!/bin/sh\n' + body + '\n')
                (stubs / command).chmod(0o755)
            update = ('[{"name":"volume","full_text":"VOL 40%"},{"name":"ethernet","full_text":"ETH 10.0.0.5"},'
                      '{"name":"wireless","full_text":"WIFI 60%"},{"name":"tztime","instance":"local","full_text":"Wed"}]')
            # i3status stays up until every handled click has logged its effects (the detached terminal and network
            # commands write later than the click is read), 20 s at most: a fixed sleep was a race on a loaded host
            want = ["[ \"$(cat {0} 2>/dev/null | grep -c '^pkill')\" -ge 5 ]", f"cat {log} 2>/dev/null | grep -q -- '-e htop'"]
            if not shutil.which('nmtui'):
                want.append(f"cat {log} 2>/dev/null | grep -q '^nm-connection-editor'")
            wait = ' && '.join(w.format(log) for w in want)
            stub('i3status', f"printf '{{\"version\":1}}\\n[\\n{update.replace('%', '%%')}\\n'; "
                             f"n=0; until {wait}; do n=$((n + 1)); [ $n -lt 200 ] || break; sleep 0.1; done")
            stub('wpctl', f'echo "wpctl $*" >> {log}; echo "Volume: 0.40"')
            stub('timeout', 'while [ "$1" = -k ]; do shift 2; done; shift; exec "$@"')
            stub('pkill', f'echo "pkill $*" >> {log}')
            stub('htop', 'exit 0')
            stub('nm-connection-editor', f'echo nm-connection-editor >> {log}')
            term = re.search(r'^term=(\S+)$', self.read('bar_status'), re.M).group(1).strip("'")
            stub(term, f'echo "{term} $*" >> {log}')
            # systemctl too: the real one reports this host's failed update units as an extra "updates" field
            for quiet in ['nmcli', 'tailscale', 'rpm', 'virsh', 'podman', 'ps', 'systemctl']:
                stub(quiet, 'exit 1')
            script = stubs / 'bar-status'
            script.write_text(self.read('bar_status'))
            # i3bar's compact JSON, then swaybar's spaced form
            clicks = ('[\n{"name":"volume","instance":"master","button":1,"x":1}\n,{ "name": "volume", "button": 4 }\n'
                      ',{"name":"mic","button":1}\n,{"name":"cpu_usage","button":1}\n,{"name":"tztime","button":1}\n'
                      ',{"name":"wireless","button":1}\n')
            result = subprocess.run(['bash', str(script)], input=clicks, capture_output=True, text=True, timeout=30,
                                    env=dict(os.environ, PATH=f'{stubs}:/usr/bin:/bin', HOME=name,
                                             BAR_OWNER_COUNT=str(stubs / 'no-owner-count')))
            self.assertEqual(result.stderr, '')
            lines = result.stdout.splitlines()
            self.assertEqual(json.loads(lines[0]), {'version': 1, 'click_events': True})
            # The script reads this host's /proc/net/route and /run/csb_ansible_compliance.json, which no stub reaches:
            # "net" exists only with a default route, and "csb" only when the compliance file says failed
            routes = Path('/proc/net/route').read_text().splitlines()[1:]
            has_route = any(f[1] == f[7] == '00000000' for f in map(str.split, routes))
            names = [b['name'] for b in json.loads(lines[-1]) if b['name'] != 'csb']
            self.assertEqual(names, ['volume', 'mic', 'agents', 'vpn0'] + ['net', 'netsum'] * has_route
                             + ['ethernet', 'wireless', 'tztime'])
            calls = log.read_text().splitlines()
            self.assertEqual([c for c in calls if c.startswith('wpctl set')], [
                'wpctl set-mute @DEFAULT_AUDIO_SINK@ toggle', 'wpctl set-volume -l 1.0 @DEFAULT_AUDIO_SINK@ 5%+',
                'wpctl set-mute @DEFAULT_AUDIO_SOURCE@ toggle'])
            self.assertIn(f'{term} -e htop', calls)
            if not shutil.which('nmtui'):  # without nmtui a network click opens nm-connection-editor
                self.assertIn('nm-connection-editor', calls)
            # i3status redraws after each handled click (a child of the bar script); the clock click does nothing
            self.assertEqual(len([c for c in calls if re.fullmatch(r'pkill -USR1 -P \d+ -x i3status', c)]), 5)

    def test_sketchybar_ram_exit_during_ps_cancels_the_popup(self):
        with tempfile.TemporaryDirectory() as name:
            # Deliver the exit while the earlier enter is waiting on its process list.
            stubs = {'__dir': name, 'sysctl': 'exit 1', 'vm_stat': 'exit 1',
                     'ps': 'SENDER=mouse.exited /bin/bash "$HOME/sketchybar_memory"'}
            items = self.run_sketchybar_script('sketchybar_memory', stubs, {'SENDER': 'mouse.entered'})
            self.assertEqual(items['ram'], {'popup.drawing': 'off'})

    def test_sketchybar_ram_popup_explains_its_color(self):
        stubs = {'sysctl': 'case "$2" in kern.memorystatus_vm_pressure_level) printf "2\\n44\\n'
                           'total = 3072.00M  used = 1730.12M  free = 1341.88M  (encrypted)\\n";; hw.pagesize) echo 16384;; esac',
                 'vm_stat': 'printf "Pages occupied by compressor:                 453822.\\n"',
                 'ps': 'printf "3600000 /opt/homebrew/bin/krunkit\\n300000 claude\\n250000 /Users/d/.local/share/claude/versions/2.1.3\\n'
                       '150000 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome\\n"'}
        with tempfile.TemporaryDirectory() as name:
            items = self.run_sketchybar_script('sketchybar_memory', {'__dir': name, **stubs}, {'SENDER': 'mouse.entered'})
            self.assertEqual(items['ram'], {'popup.drawing': 'on'})
            self.assertIn("color is macOS's memory pressure level, not the fraction", items['ram.1']['label'])
            self.assertTrue(items['ram.2']['label'].startswith('now yellow: memory pressure is high'), items['ram.2'])
            self.assertEqual(items['ram.3']['label'], "44% free by macOS's count · 6.9 GiB compressed · 1.7 GiB swapped out")
            self.assertEqual(items['ram.4']['label'],
                             'Biggest now: podman VM 3.4 GiB · Claude Code ×2 0.5 GiB · Chrome 0.1 GiB')
            self.assertIn('containers_macos_machine_memory_mb', items['ram.6']['label'])
            # the pointer leaving, or the bar's start-up run, closes it without reading anything
            for sender in ('mouse.exited', 'mouse.exited.global', 'forced'):
                self.assertEqual(self.run_sketchybar_script('sketchybar_memory', {'__dir': name, 'ps': 'exit 99'},
                                                            {'SENDER': sender}), {'ram': {'popup.drawing': 'off'}})

    def test_sketchybar_clicks_match_the_linux_bar(self):
        with tempfile.TemporaryDirectory() as name:
            stubs = Path(name)
            log = stubs / 'log'
            for command, body in {
                    'osascript': f'echo "osascript $2" >> {log}; [ "$2" = "input volume of (get volume settings)" ] && echo "$LEVEL"; exit 0',
                    'open': f'echo "open $*" >> {log}',
                    'status.sh': f'echo "status $SENDER" >> {log}'}.items():
                (stubs / command).write_text('#!/bin/sh\n' + body + '\n')
                (stubs / command).chmod(0o755)
            script = stubs / 'click.sh'
            script.write_text(re.sub(r'^plugins=.*$', f'plugins={name}', self.read('sketchybar_click'), flags=re.M))

            def click(item, **env):
                log.write_text('')
                result = subprocess.run([SKETCHYBAR_BASH, str(script), item], capture_output=True, text=True, timeout=30,
                                        env={**os.environ, 'PATH': f'{name}:/usr/bin:/bin', 'HOME': name, **env})
                self.assertEqual((result.returncode, result.stderr), (0, ''))
                return log.read_text().splitlines()
            self.assertEqual(click('vol', BUTTON='left'), [
                'osascript set volume output muted (not (output muted of (get volume settings)))', 'status volume_change'])
            self.assertEqual(click('vol', SENDER='mouse.scrolled', SCROLL_DELTA='-3'), [
                'osascript set volume output volume ((output volume of (get volume settings)) + (-5))', 'status volume_change'])
            # the rest of the same swipe, within 0.2 s, does not step again (the stamp is moved ahead here: on a loaded
            # host the first click's perl starts could use up the 0.2 s before the second click begins)
            stamp = stubs / '.cache/sketchybar/scroll'
            stamp.write_text(f'{int(time.time() * 1000) + 60000}\n')
            self.assertEqual(click('vol', SENDER='mouse.scrolled', SCROLL_DELTA='-3'), [])
            stamp.write_text('0\n')  # a swipe 0.2 s or more later steps again
            self.assertEqual(len(click('vol', SENDER='mouse.scrolled', SCROLL_DELTA='4')), 2)
            self.assertEqual(click('vol', BUTTON='right'), ['open x-apple.systempreferences:com.apple.Sound-Settings.extension'])
            # MIC: mute keeps the level, the next click restores it
            self.assertEqual(click('mic', BUTTON='left', LEVEL='60')[1:], ['osascript set volume input volume 0', 'status volume_change'])
            self.assertEqual(click('mic', BUTTON='left', LEVEL='0')[1:], ['osascript set volume input volume 60', 'status volume_change'])
            self.assertEqual(click('cpu', BUTTON='left'), ['open -a Activity Monitor'])
            self.assertEqual(click('time', BUTTON='left'), ['open -a Calendar'])
            self.assertEqual(click('wifi', BUTTON='left'), ['open x-apple.systempreferences:com.apple.wifi-settings-extension'])
            self.assertEqual(click('ai', BUTTON='left'), [])
            # The bar runs VOL's script once at start (forced, no button): no mute toggle
            self.assertEqual(click('vol', SENDER='forced'), [])
            self.assertEqual(click('ram', SENDER='mouse.scrolled', SCROLL_DELTA='2'), [])

    def test_macos_sshd_policy_is_key_only_and_tailnet_only(self):
        text = self.read('sshd_macos')
        for line in ('PasswordAuthentication no', 'KbdInteractiveAuthentication no', 'AuthenticationMethods publickey',
                     'PermitRootLogin no', 'PermitUserEnvironment no', 'MaxAuthTries 3', 'LoginGraceTime 30',
                     'X11Forwarding no', 'AllowAgentForwarding no', 'AllowTcpForwarding local', 'LogLevel VERBOSE',
                     'PermitEmptyPasswords no', 'HostbasedAuthentication no', 'GSSAPIAuthentication no',
                     'AuthorizedKeysFile .ssh/authorized_keys', 'MaxSessions 10', 'ClientAliveInterval 300',
                     'ClientAliveCountMax 2', 'UnusedConnectionTimeout 3600', 'TCPKeepAlive no', 'RekeyLimit 1G 1h',
                     'Compression no'):
            self.assertIn(line + '\n', text)
        self.assertNotIn('\nMaxStartups', text)  # no effect with one sshd -i per connection
        allow = next(line for line in text.splitlines() if line.startswith('AllowUsers '))
        users = allow.split()[1:]
        self.assertEqual([u.split('@', 1)[1] for u in users], ['100.64.0.0/10', 'fd7a:115c:a1e0::/48'])
        self.assertEqual(len({u.split('@', 1)[0] for u in users}), 1)
        # the algorithm lists are the Linux ones (group_vars), not a copy
        group_vars = yaml.safe_load((ROOT / 'group_vars/all/vars.yml').read_text())
        directives = dict(line.split(' ', 1) for line in text.splitlines() if line and not line.startswith('#'))
        self.assertEqual(directives['PubkeyAcceptedAlgorithms'], ','.join(group_vars['ssh_pubkey_accepted_algorithms']))
        for directive, var in [('Ciphers', 'ssh_ciphers'), ('MACs', 'ssh_macs'), ('KexAlgorithms', 'ssh_kex_algorithms'),
                               ('HostKeyAlgorithms', 'ssh_host_key_algorithms')]:
            self.assertEqual(directives[directive], group_vars[var], directive)
        # the Mac's defaults mirror the Linux ones: desktop_macos_ssh_X is "{{ system_ssh_X | default(<Linux value>) }}"
        linux = yaml.safe_load((ROOT / 'roles/system/defaults/main.yml').read_text())
        desktop = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        mirrors = {name: value for name, value in desktop.items() if name.startswith('desktop_macos_ssh_')
                   and str(value).startswith('{{ system_ssh_')}
        self.assertEqual(len(mirrors), 7, mirrors)
        for name, value in mirrors.items():
            match = re.fullmatch(r"\{\{ (system_ssh_\w+) \| default\((.*)\) \}\}", value)
            self.assertTrue(match, value)
            self.assertEqual(match.group(1), name.replace('desktop_macos_', 'system_'))
            self.assertEqual(yaml.safe_load(match.group(2)), linux[match.group(1)], name)

    @unittest.skipUnless(Path('/usr/sbin/sshd').exists(), 'no /usr/sbin/sshd')
    def test_macos_sshd_dropin_parses_with_this_hosts_sshd(self):
        """sshd -t on the drop-in with the algorithms this host's OpenSSH supports, as the play keeps them on a Mac."""
        if not self.host_algorithms:
            self.skipTest("this host's ssh -Q supports none of a configured algorithm list")
        sshd = Path('/usr/sbin/sshd')
        text = self.read('sshd_macos_host')
        hostkey = self.out / 'hostkey'
        if not hostkey.exists():
            subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(hostkey)], check=True)
        config = self.out / 'sshd_config'
        config.write_text(f'HostKey {hostkey}\nInclude {self.out / "sshd_macos_host"}\n')
        result = subprocess.run([str(sshd), '-t', '-f', str(config)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        # the task's validate command, sshd -t -f <drop-in alone>; it runs as root (become) with the default host
        # keys, here a readable one stands in for them
        result = subprocess.run([str(sshd), '-t', '-f', str(self.out / 'sshd_macos_host'), '-o', f'HostKey={hostkey}'],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        bad = self.out / 'sshd_macos_bad'
        bad.write_text(text.replace('Ciphers ', 'Ciphers no-such-cipher,'))
        result = subprocess.run([str(sshd), '-t', '-f', str(bad), '-o', f'HostKey={hostkey}'],
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0, 'sshd -t must reject an unknown algorithm')
        # the play's sshd -T check on this sshd's output: our drop-in first passes; a drop-in sorting before it, a
        # sshd_config without the Include, or a Match block for addresses outside the tailnet does not
        dropins = self.out / 'sshd_config.d'
        dropins.mkdir(exist_ok=True)
        shutil.copy(self.out / 'sshd_macos_host', dropins / '000-laptop-setup.conf')
        effective = self.out / 'sshd_effective'
        user = getpass.getuser()  # the drop-in was rendered with this host's ansible_facts['user_id']
        match = 'Match Address 203.0.113.0/24\n    PasswordAuthentication yes\n    AllowUsers *\n'
        match6 = 'Match Address 2000::/3\n    PasswordAuthentication yes\n    AllowUsers *\n'
        for name, earlier, include, tail, error in [
                ('ours first', None, True, '', None),
                ('earlier drop-in', 'PasswordAuthentication yes\n', True, '', 'shows .*passwordauthentication yes'),
                ('earlier AllowUsers', 'AllowUsers nobody\n', True, '', r'allowusers .*nobody@?'),
                ('no Include', None, False, '', 'shows .*passwordauthentication yes'),
                ('Match outside the tailnet', None, True, match, r'from 203\.0\.113\.5 .*shows passwordauthentication yes,'
                                                                  r'.* and allowusers \*, not'),
                ('Match outside the tailnet, IPv6 only', None, True, match6,
                 r'from 2001:db8::5 .*shows passwordauthentication yes,.* and allowusers \*, not')]:
            with self.subTest(name):
                (dropins / '000-aaa.conf').unlink(missing_ok=True)
                if earlier:
                    (dropins / '000-aaa.conf').write_text(earlier)
                effective.write_text(f'HostKey {hostkey}\n' + (f'Include {dropins}/*\n' if include else '')
                                     + 'PasswordAuthentication yes\nKbdInteractiveAuthentication yes\n' + tail)
                outputs = []
                for addr in SSHD_PROBE_ADDRESSES:
                    result = subprocess.run([str(sshd), '-T', '-f', str(effective), '-C', f'user={user},addr={addr},host=x'],
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    outputs.append(result.stdout)
                if error is None:
                    sshd_effective_check(*outputs, user=user)
                else:
                    with self.assertRaisesRegex(AssertionError, error):
                        sshd_effective_check(*outputs, user=user)

    def test_macos_sshd_dropin_uses_the_algorithms_the_play_kept(self):
        directives = dict(line.split(' ', 1) for line in self.read('sshd_macos_older').splitlines()
                          if line and not line.startswith('#'))
        self.assertEqual(directives['KexAlgorithms'], 'sntrup761x25519-sha512,curve25519-sha256')
        self.assertEqual(directives['Ciphers'], 'chacha20-poly1305@openssh.com')
        self.assertEqual(directives['MACs'], 'hmac-sha2-512-etm@openssh.com')
        self.assertEqual(directives['HostKeyAlgorithms'], 'ssh-ed25519')
        self.assertEqual(directives['PubkeyAcceptedAlgorithms'], 'ssh-ed25519,sk-ssh-ed25519@openssh.com')

    def test_macos_sshd_dropin_is_validated_before_it_lands(self):
        tasks = yaml.safe_load((ROOT / 'roles/desktop/tasks/main.yml').read_text())
        block = next(t for t in tasks if t.get('name') == 'Apply the sshd login policy and start sshd (macOS)')
        self.assertNotIn('rescue', block)  # nothing deletes the live drop-in
        names = [t['name'] for t in block['block']]
        deploy = block['block'][names.index('Deploy the sshd login policy drop-in (macOS)')]
        self.assertEqual(deploy['ansible.builtin.template']['validate'], '/usr/sbin/sshd -t -f %s')
        self.assertLess(names.index('Create missing SSH host keys (macOS)'), names.index(deploy['name']))

    def test_macos_sshd_job_listens_on_the_linux_ssh_port(self):
        text = self.read('sshd_launchd')
        self.assertIn('<string>722</string>', text)  # ssh_port, which the client config uses for the Mac
        self.assertIn('<string>/usr/libexec/sshd-keygen-wrapper</string>', text)
        import plistlib
        # one root sshd per connection: cap them like Apple's ssh.plist, or a connection flood spawns without limit
        job = plistlib.loads(text.encode())
        self.assertEqual(job['inetdCompatibility'], {'Wait': False, 'Instances': 42})
        # Apple's process keys, so sessions behave as under Remote Login (evicted iCloud files open, no pressured exit)
        process_keys = {'POSIXSpawnType': 'Interactive', 'MaterializeDatalessFiles': True,
                        'EnablePressuredExit': False, 'EnableTransactions': False}
        self.assertEqual({key: job.get(key) for key in process_keys}, process_keys)
        apple = Path('/System/Library/LaunchDaemons/ssh.plist')
        if apple.exists():  # on a Mac, the same values as Apple's own, and no key Apple's job does not have
            apple_job = plistlib.loads(apple.read_bytes())
            self.assertEqual({key: apple_job.get(key) for key in process_keys}, process_keys)
            self.assertEqual(set(job) - set(apple_job), set())
        if shutil.which('plutil'):
            result = subprocess.run(['plutil', '-lint', str(self.out / 'sshd_launchd')], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipUnless(shutil.which('zsh'), 'zsh required')
    def test_zshrc_relaxes_the_umask_under_src_only(self):
        """Container builds copy source files into images, where an image's user cannot read 0600 files."""
        block = self.read('zshrc').split('# --- umask ---\n')[1].split('# User-owned additions')[0]
        with tempfile.TemporaryDirectory() as name:
            home = Path(name).resolve()
            private = pwd.getpwuid(os.getuid()).pw_name
            names = {g.gr_gid: g.gr_name for g in grp.getgrall()}
            for gid in (os.getgid(), *os.getgroups()):
                with contextlib.suppress(KeyError):  # a directory-service gid may have no name
                    names[gid] = grp.getgrgid(gid).gr_name
            shared = next((g for g in os.getgroups() if names.get(g, private) != private), None)
            os.chown(home, -1, os.getgid())
            for folder in ('src/org/repo', 'srcother'):
                (home / folder).mkdir(parents=True)
            env = {'HOME': str(home), 'PATH': '/usr/bin:/bin'}
            walk = 'for d in ~ ~/src ~/src/org/repo ~/srcother ~/src ~; do cd $d; umask; done'
            result = subprocess.run(['zsh', '-f', '-c', block + walk], env=env, cwd=home, capture_output=True,
                                    text=True, check=True)
            self.assertEqual(result.stdout.split(), ['077', '022', '022', '077', '022', '077'], result.stderr)
            # a shell opened inside a checkout, as a terminal for a project is
            result = subprocess.run(['zsh', '-f', '-c', block + 'umask'], env=env, cwd=home / 'src/org/repo',
                                    capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.split(), ['022'], result.stderr)
            # reached by its real path, with ~/src a symlink
            (home / 'src').rename(home / 'data')
            (home / 'src').symlink_to(home / 'data')
            result = subprocess.run(['zsh', '-f', '-c', block + 'cd ~/data/org; umask'], env=env, cwd=home,
                                    capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.split(), ['022'], result.stderr)
            # a home others can enter (the macOS default) keeps everything owner-only
            home.chmod(0o755)
            for options in ('', 'setopt ksharrays globsubst; '):
                result = subprocess.run(['zsh', '-f', '-c', options + block + walk], env=env, cwd=home,
                                        capture_output=True, text=True, check=True)
                self.assertEqual(result.stdout.split(), ['077'] * 6, (options, result.stderr))
            # group access is fine for the user's own private group only (macOS homes can be open to staff)
            if names.get(os.getgid()) == private:
                os.chown(home, -1, os.getgid())
                home.chmod(0o710)
                result = subprocess.run(['zsh', '-f', '-c', block + walk], env=env, cwd=home, capture_output=True,
                                        text=True, check=True)
                self.assertEqual(result.stdout.split(), ['077', '022', '022', '077', '022', '077'], result.stderr)
            if shared is not None:
                os.chown(home, -1, shared)
                home.chmod(0o710)
                result = subprocess.run(['zsh', '-f', '-c', block + walk], env=env, cwd=home, capture_output=True,
                                        text=True, check=True)
                self.assertEqual(result.stdout.split(), ['077'] * 6, result.stderr)

    @unittest.skipUnless(shutil.which('zsh'), 'zsh required')
    def test_zshenv_sets_the_managed_path_on_the_bare_ssh_path(self):
        with tempfile.TemporaryDirectory() as name:
            home, brew = Path(name) / 'home', Path(name) / 'brew'
            gnubins = ['make', 'gnu-tar', 'gawk', 'findutils', 'grep', 'gnu-sed', 'coreutils']
            for tool in gnubins:
                (brew / 'opt' / tool / 'libexec/gnubin').mkdir(parents=True)
            (brew / 'opt/python@3.14/libexec/bin').mkdir(parents=True)
            zshenv = home / '.zshenv'
            home.mkdir()
            zshenv.write_text(self.read('zshenv').replace('/opt/homebrew', str(brew)))
            bare = '/usr/bin:/bin:/usr/sbin:/sbin'
            # zsh -c with no rc file but ~/.zshenv, as ssh and mosh run remote commands
            result = subprocess.run(['zsh', '-c', 'print -r -- $PATH'], env={'PATH': bare, 'HOME': str(home)},
                                    capture_output=True, text=True)
            expected = ([f'{home}/.local/bin', f'{home}/.npm-global/bin', f'{home}/go/bin', f'{home}/bin', f'{home}/.cargo/bin',
                         f'{home}/.krew/bin'] + [f'{brew}/opt/{t}/libexec/gnubin' for t in gnubins]
                        + [f'{brew}/opt/python@3.14/libexec/bin', f'{brew}/bin'] + bare.split(':'))
            self.assertEqual(result.stdout.strip().split(':'), expected, result.stderr)
            # sourcing it again (nested shells, .zshrc after path_helper) moves the entries back to the front, once each
            result = subprocess.run(['zsh', '-f', '-c', 'source "$1"; PATH=/usr/bin:/bin:$PATH; _laptop_path; print -r -- $PATH',
                                     'zsh', str(zshenv)], env={'PATH': bare, 'HOME': str(home)}, capture_output=True, text=True)
            self.assertEqual(result.stdout.strip().split(':'), expected, result.stderr)

    @unittest.skipUnless(shutil.which('zsh'), 'zsh required')
    def test_zshenv_points_docker_clients_at_the_podman_machine_socket(self):
        import socket
        tmp = Path(tempfile.mkdtemp(dir='/tmp'))  # short: a unix socket path is limited to ~104 bytes
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / 'podman').mkdir()

        def env_after(case, **env):
            result = subprocess.run(['zsh', '-f', '-c', 'source "$1"; print -r -- "${DOCKER_HOST-unset}|$KIND_EXPERIMENTAL_PROVIDER"',
                                     'zsh', str(self.out / case)], env={'PATH': '/usr/bin:/bin', 'HOME': str(tmp),
                                     'TMPDIR': f'{tmp}/', **env}, capture_output=True, text=True)
            self.assertEqual(result.stderr, '')
            return result.stdout.strip()
        self.assertEqual(env_after('zshenv'), 'unset|podman')  # no machine running: no DOCKER_HOST
        for case, name in [('zshenv', 'podman-machine-default'), ('zshenv_machine', "dev vm's")]:
            path = tmp / 'podman' / f'{name}-api.sock'
            server = socket.socket(socket.AF_UNIX)
            server.bind(str(path))
            self.addCleanup(server.close)
            self.assertEqual(env_after(case), f'unix://{path}|podman')
        # a DOCKER_HOST already set, or Docker Desktop's socket, wins; the user's own socket only (-O: tests run unprivileged,
        # so a socket owned by someone else cannot be made here)
        self.assertEqual(env_after('zshenv', DOCKER_HOST='tcp://127.0.0.1:2375'), 'tcp://127.0.0.1:2375|podman')
        (tmp / '.docker/run').mkdir(parents=True)
        desktop = socket.socket(socket.AF_UNIX)
        desktop.bind(str(tmp / '.docker/run/docker.sock'))
        self.addCleanup(desktop.close)
        self.assertEqual(env_after('zshenv'), 'unset|podman')
        desktop.close()
        (tmp / '.docker/run/docker.sock').unlink()
        self.assertIn('-S "$_laptop_docker_sock" \\\n  && -O "$_laptop_docker_sock" ]]', self.read('zshenv'))
        (tmp / 'podman/podman-machine-default-api.sock').unlink()
        (tmp / 'podman/podman-machine-default-api.sock').write_text('')  # a plain file, not the machine's socket
        self.assertEqual(env_after('zshenv'), 'unset|podman')

    def test_launchd_ssh_agent_starts_over_a_stale_socket(self):
        # A SIGKILL or power loss leaves the socket file behind; ssh-agent -a will not bind over it.
        import plistlib
        import socket
        args = plistlib.loads(self.read('ssh_agent_plist').encode())['ProgramArguments']
        with tempfile.TemporaryDirectory() as directory:
            stale = Path(directory) / 's.sock'
            dead = socket.socket(socket.AF_UNIX)
            dead.bind(str(stale))
            dead.close()
            agent = Path(directory) / 'ssh-agent'  # binds like ssh-agent: fails if the path exists
            agent.write_text('#!/usr/bin/env python3\nimport socket, sys\n'
                             'socket.socket(socket.AF_UNIX).bind(sys.argv[sys.argv.index("-a") + 1])\n')
            agent.chmod(0o755)
            args = [str(agent) if a.endswith('/bin/ssh-agent') else str(stale) if a.endswith('/ssh-agent.socket')
                    else a for a in args]
            result = subprocess.run(args, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_systemd_ssh_agent_starts_over_a_stale_socket(self):
        unit = self.read('ssh_agent_unit')
        socket = re.search(r'^ExecStart=\S+ .*-a (\S+)', unit, re.M).group(1)
        self.assertIn(f'ExecStartPre=-/usr/bin/rm -f {socket}\n', unit)

    def test_launchd_ssh_auth_sock_names_the_ssh_agent_socket(self):
        agent = self.read('ssh_agent_plist')
        env = self.read('ssh_auth_sock_plist')
        socket = re.search(r'<string>-a</string>\s*<string>([^<]+)</string>', agent).group(1)
        self.assertTrue(socket.endswith('/.ssh/ssh-agent.socket'), socket)
        arguments = [a.replace('&amp;', '&') for a in
                     re.findall(r'<string>([^<]*)</string>', env.split('<array>')[1].split('</array>')[0])]
        self.assertEqual(arguments[0:2] + arguments[3:], ['/bin/zsh', '-c', 'zsh', socket])
        # run the job's command with a stub launchctl: the PATH zsh -c built (from ~/.zshenv), then SSH_AUTH_SOCK,
        # which the launcher waits for
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / 'log'
            stub = Path(directory) / 'launchctl'
            stub.write_text(f'#!/bin/sh\necho "$*" >> {log}\n')
            stub.chmod(0o755)
            command = arguments[2].replace('/bin/launchctl', str(stub))
            subprocess.run(['/bin/sh', '-c', command, 'zsh', socket], env={'PATH': '/opt/x/bin:/usr/bin:/bin'}, check=True)
            self.assertEqual(log.read_text().splitlines(), ['setenv PATH /opt/x/bin:/usr/bin:/bin', f'setenv SSH_AUTH_SOCK {socket}'])
        self.assertIn('<key>RunAtLoad</key>', env)
        self.assertNotIn('KeepAlive', env)  # a one-shot at login: kept alive, launchd would rerun it forever
        if shutil.which('plutil'):
            for name in ('ssh_agent_plist', 'ssh_auth_sock_plist'):
                result = subprocess.run(['plutil', '-lint', str(self.out / name)], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_auto_apply_jobs_run_private_and_find_system_tools_first(self):
        import plistlib
        job = plistlib.loads(self.read('auto_apply_plist').encode())
        self.assertEqual(job['Label'], 'com.laptop-setup.auto-apply')
        self.assertIs(job['RunAtLoad'], False)  # not while the apply that loads it is still running
        self.assertEqual(job['StartInterval'], 4 * 3600)
        self.assertEqual(job['Umask'], 0o77)
        self.assertEqual(job['StandardInPath'], '/dev/null')
        self.assertTrue(job['ProgramArguments'][-1].endswith('/.local/bin/laptop-auto-apply'))
        service = self.read('auto_apply_service')
        unit_path = re.search(r'^Environment="PATH=([^"]+)"$', service, re.M)[1].split(':')
        self.assertIn('StandardInput=null', service.splitlines())
        self.assertIn('UMask=0077', service.splitlines())
        # A tool dropped into a user-writable directory never shadows make, git or the system's own
        for path in (job['EnvironmentVariables']['PATH'].split(':'), unit_path):
            with self.subTest(path=path):
                user = [i for i, d in enumerate(path) if d.startswith(('%h', str(Path.home())))]
                self.assertTrue(user)
                self.assertGreater(min(user), max(path.index(d) for d in ('/usr/bin', '/bin', '/usr/sbin', '/sbin') if d in path))
        self.assertEqual(job['EnvironmentVariables']['PATH'].split(':')[0], '/opt/homebrew/opt/make/libexec/gnubin')
        timer = self.read('auto_apply_timer').splitlines()
        self.assertIn('OnCalendar=*-*-* 00/4:30:00', timer)
        self.assertIn('Persistent=true', timer)
        if shutil.which('plutil'):
            result = subprocess.run(['plutil', '-lint', str(self.out / 'auto_apply_plist')], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_podman_machine_ensure_starts_a_stopped_machine_and_trims_a_running_one(self):
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            (d / 'bin').mkdir()
            # machine inspect prints $STATE / $LASTUP (fails when $STATE is unset: no machine); start is logged
            (d / 'bin/podman').write_text(
                '#!/bin/sh\n'
                'case "$1 $2" in\n'
                '  "machine inspect") [ -n "${STATE:-}" ] || exit 125\n'
                '    case "$4" in *State*) echo "$STATE" ;; *LastUp*) echo "$LASTUP" ;; esac ;;\n'
                '  "machine start") echo "start $3" >> "$LOG" ;;\n'
                '  "machine ssh") echo "ssh $3 $4 sock=${SSH_AUTH_SOCK:-}" >> "$LOG"; exit "${SSH_RC:-0}" ;;\n'
                '  *) exit 2 ;;\n'
                'esac\n')
            (d / 'bin/podman').chmod(0o755)
            hold = d / 'hold'
            script = d / 'ensure'
            stamp = d / 'trimmed'
            script.write_text(self.read('podman_ensure').replace('/HOLD-FILE-PLACEHOLDER', str(hold))
                              .replace('/TRIM-STAMP-PLACEHOLDER', str(stamp)))
            log = d / 'log'

            def run(**state):
                log.write_text('')
                result = subprocess.run(['sh', str(script)], capture_output=True, text=True, timeout=30,
                                        env={'PATH': f'{d}/bin:/usr/bin:/bin', 'LOG': str(log),
                                             'SSH_AUTH_SOCK': '/agent.sock', **state})
                return result.returncode, result.stdout, log.read_text()
            booted = '2026-11-14 09:00:00.000000 +0000 UTC'
            trimmed = 'ssh podman-machine-default sudo fstrim -a sock=\n'  # without the agent's socket
            self.assertEqual(run(STATE='running', LASTUP=booted), (0, '', trimmed))  # no stamp yet: trims
            self.assertTrue(stamp.exists())
            self.assertEqual(run(STATE='running', LASTUP=booted), (0, '', ''))  # trimmed within the hour
            os.utime(stamp, (time.time() - 2 * 3600,) * 2)
            self.assertEqual(run(STATE='running', LASTUP=booted), (0, '', trimmed))  # stamp older than an hour
            stamp.unlink()
            rc, out, log_text = run(STATE='running', LASTUP=booted, SSH_RC='1')
            self.assertEqual((rc, log_text), (0, trimmed))
            self.assertTrue(out.endswith(' trimming podman-machine-default failed\n'), out)
            self.assertTrue(stamp.exists())  # a failed trim waits for the next interval, not every check
            rc, out, started = run(STATE='stopped', LASTUP=booted)
            self.assertEqual((rc, started), (0, 'start podman-machine-default\n'))
            self.assertTrue(out.endswith(' starting podman-machine-default\n'), out)
            self.assertEqual(run(STATE='stopped', LASTUP='0001-01-01 00:00:00 +0000 UTC'), (0, '', ''))  # never booted
            self.assertEqual(run(STATE='stopped', LASTUP=''), (0, '', ''))
            self.assertEqual(run(), (0, '', ''))  # no machine yet
            hold.write_text('')
            self.assertEqual(run(STATE='stopped', LASTUP=booted), (0, '', ''))
            stamp.unlink()
            self.assertEqual(run(STATE='running', LASTUP=booted), (0, '', ''))  # on hold: left alone, not trimmed

    def test_podman_machine_ensure_prunes_weekly_before_trimming(self):
        self.assertNotIn('system prune', self.read('podman_ensure'))  # containers_prune_enabled defaults off
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            (d / 'bin').mkdir()
            (d / 'bin/podman').write_text(
                '#!/bin/sh\n'
                'case "$1 $2" in\n'
                '  "machine inspect") case "$4" in *Rootful*) echo "${ROOTFUL:-false}";; *) echo running;; esac ;;\n'
                '  "system prune") echo "pruned $CONTAINER_CONNECTION" >> "$LOG" ;;\n'
                '  "machine ssh") case "$4" in *prune*) echo "$3 $4 sock=${SSH_AUTH_SOCK:-}" >> "$LOG"; '
                'exit "${PRUNE_RC:-0}";; *) echo trim >> "$LOG";; esac ;;\n'
                'esac\n')
            (d / 'bin/podman').chmod(0o755)
            script, log, pruned, trimmed = d / 'ensure', d / 'log', d / 'pruned', d / 'trimmed'
            script.write_text(self.read('podman_ensure_prune').replace('/HOLD-FILE-PLACEHOLDER', str(d / 'hold'))
                              .replace('/TRIM-STAMP-PLACEHOLDER', str(trimmed))
                              .replace('/PRUNE-STAMP-PLACEHOLDER', str(pruned)))

            def run(**env):
                log.write_text('')
                trimmed.unlink(missing_ok=True)
                result = subprocess.run(['sh', str(script)], capture_output=True, text=True, timeout=30,
                                        env={'PATH': f'{d}/bin:/usr/bin:/bin', 'LOG': str(log),
                                             'SSH_AUTH_SOCK': '/agent.sock', 'CONTAINER_CONNECTION': 'unrelated', **env})
                return result.stdout, log.read_text()
            self.assertEqual(run(), ('', 'podman-machine-default podman system prune --force sock=\ntrim\n'))  # first run: prune, then trim
            self.assertEqual(run(), ('', 'trim\n'))  # pruned within the week
            os.utime(pruned, (time.time() - 8 * 86400,) * 2)
            self.assertEqual(run(ROOTFUL='true'), ('', 'podman-machine-default sudo podman system prune --force sock=\ntrim\n'))
            os.utime(pruned, (time.time() - 8 * 86400,) * 2)
            out, logged = run(PRUNE_RC='1')
            self.assertTrue(out.endswith(' pruning podman-machine-default failed\n'), out)
            self.assertEqual(logged, 'podman-machine-default podman system prune --force sock=\ntrim\n')  # a failed prune still trims
            pruned.unlink()
            pruned.symlink_to(d / 'missing/pruned')
            os.utime(pruned, (time.time() - 8 * 86400,) * 2, follow_symlinks=False)
            for _ in range(2):
                out, logged = run()
                self.assertEqual(logged, 'trim\n')
                self.assertIn('prune stamp', out)
            pruned.unlink()
            pruned.touch()
            (d / 'hold').write_text('')
            os.utime(pruned, (time.time() - 8 * 86400,) * 2)
            self.assertEqual(run(), ('', ''))  # on hold: left alone

    def test_podman_machine_ensure_restarts_a_bloated_vm_while_its_locks_are_free(self):
        self.assertNotIn('lockf', self.read('podman_ensure'))  # containers_macos_machine_recycle_mb defaults off
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            (d / 'bin').mkdir()
            stubs = {
                # stop and start are logged; $START_RC fails the start
                'podman': 'case "$1 $2" in\n'
                          '  "machine inspect") case "$4" in *ConfigDir*) echo /config;; *) echo running;; esac ;;\n'
                          '  "machine stop") echo "stop $3" >> "$LOG"; exit "${STOP_RC:-0}" ;;\n'
                          '  "machine start") echo "start $3" >> "$LOG"; exit "${START_RC:-0}" ;;\n'
                          '  "machine ssh") echo trim >> "$LOG" ;;\n'
                          'esac\n',
                'plutil': '[ "$2" = ImagePath.Path ] && [ "$6" = /config/podman-machine-default.json ] && echo "$DISK"\n',
                # Exercise the old pgrep pattern too. The overlapping name appears first.
                # The next query after locking is after the stop, when only a live test VM keeps its disk.
                'pgrep': 'ps | grep -E -- "$5" | cut -d" " -f1\n',
                'ps': 'echo "${OTHER_ONLY:-777} S /bin/krunkit --device virtio-blk,path=${DISK%-arm64.raw}-other-arm64.raw"\n'
                      '[ -z "$OTHER_ONLY" ] || exit 0\n'
                      '[ -n "$VMPID" ] || exit 0\n'
                      'if grep -q "^lock " "$LOG"; then\n'
                      '  if [ -n "$REUSED" ]; then echo "$VMPID S /bin/vfkit --device virtio-blk,path=/other.raw"; exit; fi\n'
                      '  /bin/ps -p "$VMPID" -o stat= -o command= | grep -v "^ *Z" | grep -q /krunkit || exit 0\n'
                      'fi\n'
                      'echo "$VMPID S /bin/krunkit --device virtio-blk,path=$DISK"\n'
                      '[ -z "$DUPLICATE" ] || echo "888 S /bin/vfkit --device virtio-blk,path=$DISK"\n',
                'top': '[ "$1 $2 $3 $4 $5 $6" = "-l 1 -pid $VMPID -stats mem" ] || exit 2\nprintf "PID MEM\\n%s\\n" "$MEM"\n',
                # a lock named in $HELD is busy (75); otherwise logs it and runs the rest
                'lockf': '[ "$1 $2 $3 $4" = "-k -s -t 0" ] || exit 2\n'
                         '[ -n "${LOCKF_RC:-}" ] && exit "$LOCKF_RC"\n'
                         'case "|$HELD|" in *"|$5|"*) exit 75 ;; esac\n'
                         'echo "lock $5" >> "$LOG"; shift 5; exec "$@"\n',
            }
            for stub, body in stubs.items():
                (d / 'bin' / stub).write_text('#!/bin/sh\n' + body)
                (d / 'bin' / stub).chmod(0o755)
            script, log, recycled = d / 'ensure', d / 'log', d / 'recycled'
            script.write_text(self.read('podman_ensure_recycle').replace('/HOLD-FILE-PLACEHOLDER', str(d / 'hold'))
                              .replace('/TRIM-STAMP-PLACEHOLDER', str(d / 'trimmed'))
                              .replace('/RECYCLE-STAMP-PLACEHOLDER', str(recycled)))
            locks = "lock /LOCK-A-PLACEHOLDER\nlock /lab locks/it's.lock\n"
            restarted = locks + 'stop podman-machine-default\nstart podman-machine-default\n'

            def run(trimmed=True, **env):
                log.write_text('')
                if trimmed:
                    (d / 'trimmed').touch()  # trimmed this hour: the log shows only the recycle
                # Only the polite and stubborn cases use a real process.
                result = subprocess.run(['sh', str(script)], capture_output=True, text=True, timeout=60,
                                        env={'PATH': f'{d}/bin:/usr/bin:/bin', 'LOG': str(log), 'VMPID': '99999999',
                                             'DISK': '/data/machine/applehv/podman-machine-default-arm64.raw',
                                             **env})
                return result.returncode, result.stdout, log.read_text()
            self.assertEqual(run(MEM='20G', OTHER_ONLY='99999999'), (0, '', ''))
            self.assertEqual(run(MEM='20G', DUPLICATE='1'), (0, '', ''))
            self.assertEqual(run(MEM='12G'), (0, '', ''))  # 12288 MB: not over
            self.assertEqual(run(MEM='9000M+'), (0, '', ''))
            self.assertEqual(run(MEM='900K'), (0, '', ''))
            self.assertEqual(run(MEM=''), (0, '', ''))  # the process ended: top prints only its header
            self.assertFalse(recycled.exists())
            rc, out, logged = run(MEM='13G', REUSED='1')
            self.assertEqual((rc, logged), (0, restarted))
            self.assertTrue(out.endswith(' restarting podman-machine-default at 13312 MB\n'), out)
            self.assertEqual(run(MEM='20G'), (0, '', ''))  # restarted within 6h
            os.utime(recycled, (time.time() - 7 * 3600,) * 2)
            self.assertEqual(run(MEM='20G', HELD="/lab locks/it's.lock"), (0, '', 'lock /LOCK-A-PLACEHOLDER\n'))  # busy
            (d / 'trimmed').unlink()
            self.assertEqual(run(False, MEM='20G', HELD='/LOCK-A-PLACEHOLDER'), (0, '', 'trim\n'))  # busy: trims as usual
            self.assertLess(recycled.stat().st_mtime, time.time() - 6 * 3600)  # busy: tried again at the next check
            self.assertEqual(run(MEM='20G', VMPID=''), (0, '', ''))  # no VM process found
            rc, out, logged = run(MEM='20G', START_RC='1')
            self.assertEqual((rc, logged), (0, restarted))
            self.assertTrue(out.endswith(' restarting podman-machine-default failed (1)\n'), out)
            os.utime(recycled, (time.time() - 7 * 3600,) * 2)
            rc, out, logged = run(MEM='20G', STOP_RC='1')
            self.assertEqual((rc, logged), (0, restarted))  # a failed stop: the VM process is gone, so it starts
            self.assertNotIn('failed', out)
            os.utime(recycled, (time.time() - 7 * 3600,) * 2)
            rc, out, logged = run(MEM='20G', LOCKF_RC='73')  # a lock file that cannot be opened
            self.assertEqual((rc, out.split(' ', 2)[2], logged), (0, 'restarting podman-machine-default failed (73)\n', ''))
            self.assertGreater(recycled.stat().st_mtime, time.time() - 60)  # logged once per interval, not every check
            # a VM process that outlives the stop is ended before the start: TERM, or KILL when it ignores TERM
            (d / 'krunkit').write_text('#!/bin/sh\n[ "$1" = stubborn ] && trap "" TERM\nwhile :; do sleep 1; done\n')
            (d / 'krunkit').chmod(0o755)
            for kind in ('polite', 'stubborn'):
                vm = subprocess.Popen([str(d / 'krunkit'), kind], start_new_session=True)
                try:
                    time.sleep(0.5)
                    os.utime(recycled, (time.time() - 7 * 3600,) * 2)
                    started = time.time()
                    rc, out, logged = run(MEM='20G', VMPID=str(vm.pid))
                    self.assertEqual((rc, logged), (0, restarted), kind)
                    self.assertIsNotNone(vm.wait(timeout=5), kind)
                    self.assertEqual(vm.returncode, -9 if kind == 'stubborn' else -15)
                    self.assertGreater(time.time() - started, 19 if kind == 'stubborn' else 9)
                    self.assertNotIn('failed', out)
                finally:
                    if vm.poll() is None:
                        os.killpg(vm.pid, signal.SIGKILL)
            # a podman that ignores TERM must not hold the locks for good: the watchdog (10 minutes, 10 s here 1 s) ends it with KILL
            script.write_text(script.read_text().replace('sleep 600 &&', 'sleep 1 &&').replace('&& sleep 10 &&', '&& sleep 1 &&'))
            (d / 'bin/podman').write_text('#!/bin/sh\ncase "$1 $2" in\n  "machine inspect") case "$4" in *ConfigDir*) echo /config;; *) echo running;; esac ;;\n  "machine stop") trap "" TERM; while :; do sleep 1; done ;;\n'
                                          '  "machine start") echo "start $3" >> "$LOG" ;;\nesac\n')
            os.utime(recycled, (time.time() - 7 * 3600,) * 2)
            started = time.time()
            rc, out, logged = run(MEM='20G')
            self.assertEqual((rc, logged), (0, locks + 'start podman-machine-default\n'))
            self.assertLess(time.time() - started, 30)  # without the KILL the stop never returned
            os.utime(recycled, (time.time() - 7 * 3600,) * 2)
            (d / 'hold').touch()
            self.assertEqual(run(MEM='20G'), (0, '', ''))  # on hold: left alone
        unguarded = self.read('podman_ensure_recycle_unguarded')
        self.assertNotIn('lockf -k', unguarded)
        self.assertIn('nothing guards the restart', unguarded)
        self.assertIn('-mmin -60 ', unguarded)  # 0 hours: at least 1

    def test_audit_rules_set_backlog_before_rules(self):
        lines = [l for l in self.read('audit').splitlines() if l and not l.startswith('#')]
        self.assertEqual(lines.count('-b 8192'), 1)
        self.assertLess(lines.index('-b 8192'), min(i for i, l in enumerate(lines) if l.startswith(('-w', '-a'))))


class ShippedFileTests(unittest.TestCase):
    def test_global_gitignore_ignores_build_files_not_directories(self):
        with tempfile.TemporaryDirectory() as name:
            repo = Path(name)
            for path in ('conf.d/a.conf', 'tags/post.md', 'dep.d', 'tags', 'TAGS', 'main.o'):
                (repo / path).parent.mkdir(parents=True, exist_ok=True)
                if path != 'tags':
                    (repo / path).touch()
            (repo / 'sub').mkdir()
            (repo / 'sub/tags').touch()
            env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', HOME=name)
            subprocess.run(['git', 'init', '-q', name], env=env, check=True)
            result = subprocess.run(['git', '-c', f'core.excludesFile={ROOT / "roles/dotfiles/files/gitignore_global"}',
                                     'status', '--porcelain', '-uall'], cwd=name, env=env, capture_output=True,
                                    text=True, check=True)
            self.assertEqual(sorted(line[3:] for line in result.stdout.splitlines()),
                             ['conf.d/a.conf', 'tags/post.md'])

    def test_units_hardening_matches_selinux_constraints(self):
        aide = (ROOT / 'roles/system/files/aide-check.service').read_text()
        active = [l for l in aide.splitlines() if not l.lstrip().startswith('#')]
        self.assertFalse([l for l in active if l.startswith('NoNewPrivileges')])
        setuid = (ROOT / 'roles/system/files/setuid-scan.service').read_text().splitlines()
        self.assertIn('ExecStart=/usr/bin/bash /usr/local/lib/setuid-scan.sh', setuid)
        self.assertIn('StateDirectory=setuid-scan', setuid)
        self.assertFalse([l for l in setuid if l.startswith('ReadWritePaths')])
        prune = [l for l in (ROOT / 'roles/containers/files/podman-prune.service').read_text().splitlines()
                 if not l.startswith('#')]
        for forbidden in ('NoNewPrivileges', 'PrivateTmp', 'ProtectSystem', 'ProtectHome', 'RestrictNamespaces',
                          'PrivateUsers', 'PrivateDevices', 'CapabilityBoundingSet',
                          'ProtectHostname', 'ProtectClock'):
            self.assertFalse([l for l in prune if l.startswith(forbidden)], forbidden)

    def test_aide_log_rules_use_growing_not_deprecated_S(self):
        text = (ROOT / 'roles/system/tasks/aide.yml').read_text()
        rules = re.findall(r"line: '(/var/log/\S+ [^']+)'", text)
        self.assertGreaterEqual(len(rules), 3)
        for rule in rules:
            self.assertIn('+growing+s+', rule)
            self.assertNotRegex(rule, r'\+S\b')

    def test_commit_msg_hook_chains_repo_hook_from_linked_worktree(self):
        hook = ROOT / 'roles/dotfiles/files/git-template-commit-msg'
        with tempfile.TemporaryDirectory() as directory:
            # As deployed: the global core.hooksPath is where the global hook lives (else git would run .git/hooks
            # itself, and the global hook rightly would not chain into the directory git runs from).
            (Path(directory) / 'gitconfig').write_text(f'[core]\n\thooksPath = {hook.parent}\n')
            env = dict(os.environ, GIT_CONFIG_GLOBAL=str(Path(directory) / 'gitconfig'), GIT_CONFIG_SYSTEM='/dev/null',
                       GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@example.test',
                       GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@example.test', PATH='/usr/bin:/bin')
            repo = Path(directory) / 'repo'
            work = Path(directory) / 'linked'
            run = lambda *a, cwd=repo: subprocess.run(a, cwd=cwd, env=env, check=True, capture_output=True)
            run('git', 'init', '-q', str(repo), cwd=directory)
            run('git', 'commit', '-q', '--allow-empty', '-m', 'init')
            run('git', 'worktree', 'add', '-q', str(work))
            marker = Path(directory) / 'ran'
            repo_hook = repo / '.git/hooks/commit-msg'
            repo_hook.write_text(f'#!/bin/sh\necho "$1" > {marker}\nexit "${{HOOK_EXIT:-0}}"\n')
            repo_hook.chmod(0o755)
            msg = Path(directory) / 'msg'
            msg.write_text('Docs: note\n\nSigned-off-by: T <t@example.test>\n')
            result = subprocess.run(['bash', str(hook), str(msg)], cwd=work, env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(marker.read_text().strip(), str(msg), 'repo hook not found from linked worktree')
            result = subprocess.run(['bash', str(hook), str(msg)], cwd=work, env=dict(env, HOOK_EXIT='7'),
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 7, 'repo hook failure must abort the commit')


    def test_a_file_path_in_the_vault_never_overwrites_a_key_file(self):
        """Each private key deploy is preceded by an assert that the vault value is a key block, not a pasted path."""
        tasks = yaml.safe_load((ROOT / 'roles/ssh/tasks/main.yml').read_text())
        names = [t.get('name', '') for t in tasks]
        block = '-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk=\n-----END OPENSSH PRIVATE KEY-----\n'
        from ansible.template import Templar, trust_as_template

        loader = yaml.safe_load((ROOT / 'common/tasks/load_secrets.yml').read_text())
        validation = next(t for t in loader if t.get('name') == 'Validate selected private key blocks before any writes')
        for key, deploy in [('vault_ssh_auth_key', 'Deploy SSH auth key'),
                            ('vault_ssh_signing_key', 'Deploy SSH signing key'),
                            ('vault_rh_git_key', 'Deploy Red Hat internal git key')]:
            guard = tasks[names.index(deploy) - 1]
            for check in (validation, guard):
                with self.subTest(key=key, check=check['name']):
                    self.assertIn(key, validation['loop'])
                    that = trust_as_template(check['ansible.builtin.assert']['that'])
                    spaced = block.replace('rZXk=\n', 'rZXk=  \n') + '  '
                    self.assertTrue(Templar(variables={**check['vars'], '_secrets': {key: spaced}, 'item': key})
                                    .evaluate_conditional(that))
                    for value in (block, block.replace('\n', '\r\n'), '/home/me/.ssh/id_ed25519_sk', '~/.ssh/id_ed25519_sk',
                                  'sk-ssh-ed25519@openssh.com AAAA', block.splitlines()[0], block.replace('END OPENSSH', 'END RSA'),
                                  block.replace('b3BlbnNzaC1rZXk=', ''), block + block):
                        renderer = Templar(variables={**check['vars'], '_secrets': {key: value}, 'item': key})
                        self.assertEqual(renderer.evaluate_conditional(that), value.replace('\r\n', '\n') == block, value)
        guard = next(t for t in loader if t.get('name') == 'Validate the selected signing public key before any writes')
        pattern = re.search(r"match\('(.*)'\)", guard['ansible.builtin.assert']['that']).group(1)
        self.assertFalse(re.match(pattern, '/home/me/.ssh/id_ed25519_sk_signing.pub'))
        self.assertTrue(re.match(pattern, 'sk-ssh-ed25519@openssh.com AAAAC3 signing'))

    def test_acli_token_goes_only_over_stdin_with_no_log(self):
        tasks = yaml.safe_load((ROOT / 'roles/claude/tasks/acli.yml').read_text())

        def walk(items):
            for task in items:
                yield task
                yield from walk(task.get('block', []))
        using = [t for t in walk(tasks) if 'block' not in t and re.search(r'{{[^}]*\b_secrets\.vault_acli_api_token', yaml.safe_dump(t))]
        self.assertTrue(using)
        for task in using:
            self.assertTrue(task.get('no_log'), task.get('name'))
            command = task.get('ansible.builtin.command', {})
            self.assertNotIn('acli_api_token', yaml.safe_dump(command.get('argv', [])), task.get('name'))
            self.assertIn('acli_api_token', command.get('stdin', ''), task.get('name'))
        stub = subprocess.run(['git', 'show', ':secrets/vault.yml'], cwd=ROOT,
                              check=True, capture_output=True, text=True).stdout
        self.assertIn("vault_acli_api_token: ''", stub)

    def test_swarm_gh_token_tasks_are_wired_secret_tagged_and_never_log_the_token(self):
        main = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
        include = next(t for t in main if 'swarm_gh.yml' in str(t.get('ansible.builtin.include_tasks')))
        self.assertIn('swarm_gh', include['tags'])
        self.assertIn('swarm_gh', include['ansible.builtin.include_tasks']['apply']['tags'])
        outer = yaml.safe_load((ROOT / 'roles/claude/tasks/swarm_gh.yml').read_text())
        token_include = next(t for t in outer if 'swarm_gh_token.yml' in str(t.get('ansible.builtin.include_tasks')))
        self.assertIn('secret', token_include['tags'])  # NOKEY=1 skips it
        self.assertIn('secret', token_include['ansible.builtin.include_tasks']['apply']['tags'])
        text = yaml.safe_dump(outer)
        self.assertNotIn('_secrets', text)  # the wrapper deploy never touches the vault value

        def walk(items):
            for task in items:
                yield task
                yield from walk(task.get('block', []))
        tasks = yaml.safe_load((ROOT / 'roles/claude/tasks/swarm_gh_token.yml').read_text())
        for task in walk(tasks):
            if 'block' in task:
                continue
            body = yaml.safe_dump({key: value for key, value in task.items() if key not in ('name', 'vars', 'when')})
            self.assertNotIn('_secrets', body, task['name'])  # only a task-level var holds the vault value
            if '_swarm_gh_token' in body:
                self.assertTrue(task.get('no_log'), task['name'])
        stub = subprocess.run(['git', 'show', ':secrets/vault.yml'], cwd=ROOT,
                              check=True, capture_output=True, text=True).stdout
        self.assertIn("vault_gh_review_token: ''", stub)
        self.assertEqual(json.loads((ROOT / 'scripts/secret-vars.json').read_text()).get('gh_review_token'),
                         'vault_gh_review_token')

    def test_the_token_folder_is_not_the_signed_swarm_folder_nor_inside_it(self):
        """fleet-sign deletes any other file in agent_swarm_dir and the signed folder is hashed whole: the token lives apart."""
        defaults = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())
        swarm = re.search(r"~ '/(\.config/[^']+)'", defaults['agent_swarm_dir']).group(1)
        wrapper = re.search(r"^TOKEN_DIR = '([^']+)'", (ROOT / 'roles/claude/files/swarm-gh.py').read_text(), re.M).group(1)
        task = yaml.safe_load((ROOT / 'roles/claude/tasks/swarm_gh_token.yml').read_text())
        text = yaml.safe_dump(task)
        folders = {wrapper} | set(re.findall(r"user_dir'\] \}\}/(\.config/[\w./-]+?)(?:/gh-review-token)?['\"\n]", text))
        self.assertEqual(folders, {wrapper}, 'the wrapper and the apply task name the same folder')
        for folder in folders:
            self.assertNotEqual(folder.rstrip('/'), swarm)
            self.assertFalse(folder.startswith(swarm + '/'), folder)
            self.assertFalse(swarm.startswith(folder.rstrip('/') + '/'), folder)
        for rule in (f'~/{wrapper}/**', ):
            self.assertIn(rule, defaults['claude_deny_sensitive'])
            self.assertNotIn(f'~/{swarm}/**', defaults['claude_deny_sensitive'])

    def test_grok_home_is_denied_and_external_telemetry_off(self):
        defaults = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())
        self.assertIn('~/.grok-personal/**', defaults['claude_deny_sensitive'])
        self.assertRegex((ROOT / 'roles/grok/templates/grok.sh.j2').read_text(), r'(?m)^export [^#]*\bGROK_EXTERNAL_OTEL=0\b')

    def test_swarm_gh_token_file_is_written_private_or_reported_pending(self):
        tasks = yaml.safe_load((ROOT / 'roles/claude/tasks/swarm_gh_token.yml').read_text())
        token = 'github_pat_EXAMPLE0123456789abcdefghij_KLMNOP'
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            home.mkdir()
            swarm = home / '.config/laptop-setup/gh-review'
            target = swarm / 'gh-review-token'

            def apply(value):
                variables = {'ansible_facts': {'user_dir': str(home), 'user_uid': os.geteuid()}}
                if value is not None:
                    variables['_secrets'] = {'vault_gh_review_token': value}
                return run_tasks(tasks, variables)

            def pending(results):
                return any('pending: no token in the vault' in str(r.get('msg', '')) for r in results)

            for value in (None, '', '   '):  # no vault, an empty stub: pending, nothing created
                self.assertTrue(pending(apply(value)), repr(value))
                self.assertFalse(swarm.exists(), repr(value))
            results = apply(token)
            self.assertFalse(pending(results))
            self.assertNotIn(token, json.dumps(results))  # no_log hides it from every result
            self.assertEqual(target.read_text(), token + '\n')
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(swarm.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(swarm.parent.stat().st_mode), 0o700)
            self.assertTrue(pending(apply('')))  # an empty vault value later leaves the existing file alone
            self.assertEqual(target.read_text(), token + '\n')
            target.chmod(0o644)
            apply(token)  # a loose file is tightened
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
            target.unlink()
            elsewhere = Path(directory) / 'elsewhere'
            elsewhere.write_text('keep')
            target.symlink_to(elsewhere)  # a symlink on the path fails the play and nothing is written through it
            with self.assertRaises(AssertionError):
                apply(token)
            self.assertEqual(elsewhere.read_text(), 'keep')
            target.unlink()
            for parent in (swarm, swarm.parent, home / '.config'):
                moved = home / 'moved'
                parent.rename(moved)
                parent.symlink_to(moved)
                with self.assertRaises(AssertionError):
                    apply(token)
                self.assertFalse(target.exists())
                parent.unlink()
                moved.rename(parent)
                parent.chmod(0o777)
                with self.assertRaises(AssertionError):
                    apply(token)
                parent.chmod(0o700)
            target.mkdir()
            with self.assertRaises(AssertionError):
                apply(token)
            self.assertEqual(list(target.iterdir()), [])

    def test_acli_login_runs_alone_under_its_tag_with_a_default_site(self):
        """make acli-login runs --tags common,acli: the include and every task it pulls in carry the acli tag."""
        main = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
        include = next(t for t in main if t.get('name') == 'Log acli in to Jira from the vault')
        self.assertIn('acli', include['tags'])
        self.assertIn('acli', include['ansible.builtin.include_tasks']['apply']['tags'])
        self.assertIn('--tags common,acli --skip-tags become', (ROOT / 'Makefile').read_text())
        defaults = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())
        site = jinja2.Environment().from_string(defaults['acli_site'])
        self.assertEqual(site.render(profile='work'), 'redhat.atlassian.net')
        self.assertEqual(site.render(), 'redhat.atlassian.net')  # profile unset means work
        self.assertEqual(site.render(profile='personal'), '')  # opt-in: personal machines share the vault
        smoke = (ROOT / 'scripts/smoke-test.sh').read_text()
        self.assertIn('if [[ "$profile" == "work" ]]; then _acli_site=redhat.atlassian.net; else _acli_site=""; fi',
                      smoke)

    def test_acli_calls_use_the_resolved_timeout_and_check_the_macos_keychain(self):
        """macOS has no bare timeout without gnubin, and a locked Keychain (SSH) must stop the login like Linux's."""
        tasks = yaml.safe_load((ROOT / 'roles/claude/tasks/acli.yml').read_text())

        def walk(items):
            for task in items:
                yield task
                yield from walk(task.get('block', []))
        for task in walk(tasks):
            argv = task.get('ansible.builtin.command', {}).get('argv', [])
            if '{{ _acli_bin }}' in argv:
                self.assertEqual(argv[0], '{{ _acli_timeout_bin }}', task['name'])
                self.assertEqual(argv[2], '{{ _acli_bin }}', task['name'])
            self.assertNotIn('acli', argv, task['name'])  # bare acli: not on make's PATH on macOS
        keychain = next(t for t in walk(tasks) if 'security' in t.get('ansible.builtin.command', {}).get('argv', []))
        self.assertIn('is_macos', keychain['when'])
        marker = next(t for t in tasks if t.get('name') == 'Mark that the vault holds an acli token')
        self.assertEqual(marker['ansible.builtin.copy']['mode'], '0600')
        self.assertNotIn('{{', marker['ansible.builtin.copy']['content'])  # fixed text: no secret, not even a digest
        main = yaml.safe_load((ROOT / 'roles/claude/tasks/main.yml').read_text())
        cleanup = next(t for t in main if t.get('name') == 'Remove the acli token marker when no acli login is configured')
        self.assertEqual(cleanup['ansible.builtin.file']['state'], 'absent')
        for condition in ('acli_login_enabled', 'acli_site'):
            self.assertIn(condition, cleanup['when'])
        self.assertNotIn('_secrets', cleanup['when'])
        self.assertNotIn('profile', cleanup['when'])  # the login runs on every profile, so the marker stays on each
        decide = next(t for t in tasks if t.get('name') == 'Decide whether the keyring allows an acli login')
        self.assertIn('_acli_keychain', decide['ansible.builtin.set_fact']['_acli_keyring_ok'])

    def test_global_commit_msg_hook_allows_other_repo_conventions(self):
        """The global hook runs in every repo: it must require sign-off but not this repo's style."""
        hook = ROOT / 'roles/dotfiles/files/git-template-commit-msg'
        env = dict(os.environ, GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_SYSTEM='/dev/null', PATH='/usr/bin:/bin')
        with tempfile.TemporaryDirectory(dir=non_temp_dir()) as directory:  # under /tmp the sign-off rule is skipped
            subprocess.run(['git', 'init', '-q', directory], env=env, check=True)
            msg = Path(directory) / 'msg'
            for subject in ('ovnkube: fix leak in node controller', 'Fix typo.', 'Added a test'):
                msg.write_text(subject + '\n\nSigned-off-by: T <t@example.test>\n')
                result = subprocess.run(['bash', str(hook), str(msg)], cwd=directory, env=env,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, f'{subject!r}: {result.stderr}')
            msg.write_text('ovnkube: fix leak\n')
            result = subprocess.run(['bash', str(hook), str(msg)], cwd=directory, env=env,
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0, 'missing Signed-off-by must be rejected')

def non_temp_dir():
    """A directory outside every temp location, for repositories the global hooks treat as real."""
    path = Path.home() / '.cache/laptop-setup-tests'
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


def run_tasks(tasks, variables, check=False):
    """Run production tasks on localhost with fixture variables (in check mode with check=True); return the json
    callback's task results."""
    import json
    with tempfile.TemporaryDirectory() as directory:
        playbook = Path(directory) / 'play.yml'
        playbook.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False, 'vars': variables,
                                             'tasks': tasks}]))
        result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(playbook)] + (['--check'] if check else []), cwd=ROOT,
                                env=dict(os.environ, ANSIBLE_STDOUT_CALLBACK='json',
                                         ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
                                capture_output=True, text=True, timeout=max(120, TEST_TIMEOUT))
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    output = json.JSONDecoder().raw_decode(result.stdout)[0]  # warnings may follow the JSON
    return [t['hosts']['localhost'] for t in output['plays'][0]['tasks']]


def production_task(path, name):
    """A copy of the named task, found inside blocks too."""
    def walk(tasks):
        for task in tasks or []:
            yield task
            for key in ('block', 'rescue', 'always'):
                yield from walk(task.get(key))
    return dict(next(t for t in walk(yaml.safe_load((ROOT / path).read_text())) if t.get('name') == name))



# the play's probes: tailnet and outside addresses (TEST-NET-3, 2001:db8::/32, link-local), IPv4 and IPv6
SSHD_PROBE_ADDRESSES = ['100.64.0.1', '203.0.113.5', 'fd7a:115c:a1e0::1', '2001:db8::5', 'fe80::1']


def sshd_effective_check(*outputs, user='u', allow_from=None):
    """Run the play's check of sshd -T output, one output per probe address (the last one repeats); raises
    AssertionError with its message when it fails."""
    task = production_task('roles/desktop/tasks/main.yml', 'Check the effective sshd settings are key-only and this user only (macOS)')
    if allow_from is None:
        allow_from = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())['desktop_macos_ssh_allow_from']
    results = [{'item': addr, 'stdout_lines': outputs[min(i, len(outputs) - 1)].splitlines()}
               for i, addr in enumerate(SSHD_PROBE_ADDRESSES)]
    run_tasks([task], {'_desktop_sshd_effective': {'results': results}, 'ansible_facts': {'user_id': user},
                       'desktop_macos_ssh_allow_from': allow_from,
                       'desktop_macos_sshd_dropin': '/etc/ssh/sshd_config.d/000-laptop-setup.conf'})

# Root commands: every task that runs with become (on the task, a block or an include site) is checked unless a `when`
# limits it to Linux. A term limits it when it is one of these; a `when` list is ANDed, as are the ` and ` parts of a
# term without ` or `. _packages_linux_x86_work ANDs is_linux (checked in the test).
LINUX_TERM = re.compile(
    r"""(is_linux|is_dnf5?|is_apt|is_rhel|is_fedora|csb_rhel|_packages_linux_x86_work|not\s+is_macos
    |ansible_facts\[['"]system['"]\](\s*\|\s*default\(['"]\w+['"]\))?\s*==\s*['"]Linux['"]
    )(\s*\|\s*bool)?""", re.X)
ROOT_COMMAND_MODULES = ('ansible.builtin.command', 'ansible.builtin.shell')
# run a command in a form not read here, or by a short name that a collection could shadow
ROOT_REJECTED_MODULES = {'raw', 'script', 'command', 'shell', 'expect', 'ansible.builtin.raw', 'ansible.builtin.script',
                         'ansible.builtin.expect', 'ansible.legacy.raw', 'ansible.legacy.script', 'ansible.legacy.command',
                         'ansible.legacy.shell', 'ansible.legacy.expect'}
INCLUDE_MODULES = ('ansible.builtin.include_tasks', 'ansible.builtin.import_tasks', 'include_tasks', 'import_tasks')
INCLUDE_ROLE_MODULES = ('ansible.builtin.include_role', 'ansible.builtin.import_role', 'include_role', 'import_role')
FALSE_WORDS = {'false', 'no', 'off', '0', 'n', 'f'}
SHELL_BUILTINS = {'[', '[[', 'test', 'echo', 'printf', 'true', 'false', ':', 'exit', 'return', 'set', 'cd', 'export', 'local',
                  'read', 'unset', 'shift', 'break', 'continue', 'wait', 'trap', 'umask'}  # no PATH lookup
SHELL_PREFIX_WORDS = {'if', 'then', 'else', 'elif', 'do', 'while', 'until', '!', '{', '(', 'time', 'exec'}
SHELL_SKIP_WORDS = {'fi', 'done', '}', ')', 'esac', 'for', 'case'}


def become_on(value):
    """Fail closed: a become value that is not clearly false (a template, "True", an empty value, ...) counts as root."""
    if value is False or (isinstance(value, int) and not isinstance(value, bool) and value == 0):
        return False
    return not (isinstance(value, str) and value.strip().lower() in FALSE_WORDS)


def linux_only(when):
    for term in when if isinstance(when, list) else [] if when is None else [when]:
        term = str(term).strip()
        parts = [term] if ' or ' in term else re.split(r'\s+and\s+', term)
        if any(LINUX_TERM.fullmatch(part.strip()) for part in parts):
            return True
    return False


def shell_command_words(cmd):
    """The command word of each simple command in a shell string (Jinja expressions kept verbatim)."""
    jinja = []

    def hide(match):
        jinja.append(match.group(0))
        return f'\0{len(jinja) - 1}\0'
    cmd = re.sub(r'{{.*?}}|{%.*?%}', hide, cmd, flags=re.S)
    cmd = re.sub(r'\$\(\(.*?\)\)', 'ARITH', cmd, flags=re.S)  # arithmetic, not a command substitution
    cmd = re.sub(r'\d*[<>]&\d*-?|&>>?', ' ', cmd)  # fd redirections, not a background &
    words = []
    for segment in re.split(r'&&|\|\||\$\(|[;|&\n`]', cmd):
        tokens = segment.split()
        while tokens and (tokens[0] in SHELL_PREFIX_WORDS or re.match(r'[A-Za-z_]\w*=', tokens[0])):
            tokens.pop(0)  # keywords and VAR=value assignments before the command
        if not tokens or tokens[0] in SHELL_SKIP_WORDS or tokens[0].startswith('#'):
            continue
        word = tokens[0].lstrip('("\'{').rstrip(')"\'')
        if word and word not in SHELL_BUILTINS:
            words.append(re.sub(r'\0(\d+)\0', lambda m: jinja[int(m.group(1))], word))
    return words


class RootCommandScan:
    """Commands that run as root outside Linux-only `when`s, following blocks, include/import_tasks and
    include/import_role (tasks_from; that role's handlers are scanned as entry points).

    Known limits, not scanned: site.yml's own play tasks (pre_tasks, tasks, post_tasks); a bare name behind a full-path
    wrapper, since only the first word of each simple command is read (/bin/sh -c 'launchctl ...', ... | /usr/bin/xargs
    launchctl, /usr/bin/env launchctl); become set through the ansible_become variable or the command line.
    """

    def __init__(self, load=None):
        self.load = load or (lambda path: yaml.safe_load((ROOT / path).read_text()) or [])
        self.seen = set()
        self.commands = []  # (path, task name, command word)
        self.rejected = []  # (path, task name, module)

    @staticmethod
    def resolve(path, include):
        role = path.split('/')[1] if path.startswith('roles/') else None
        include = str(include).replace('{{ role_path }}', f'roles/{role}').replace('{{ common_project_root }}/', '')
        if '{{' in include:
            raise AssertionError(f'{path}: cannot resolve include {include}')
        if not include.startswith(('roles/', 'common/')):
            include = str(Path(path).parent / include)  # relative to the including file
        return os.path.normpath(include)

    def scan(self, path, become=False, linux=False):
        if (path, become, linux) not in self.seen:
            self.seen.add((path, become, linux))
            self.walk(path, self.load(path), become, linux)

    def walk(self, path, tasks, become, linux):
        for task in tasks or []:
            task_become = become_on(task['become']) if 'become' in task else become
            task_linux = linux or linux_only(task.get('when'))
            for key in ('block', 'rescue', 'always'):
                self.walk(path, task.get(key), task_become, task_linux)
            for module in INCLUDE_MODULES:
                if module in task:
                    args = task[module]
                    apply = (args.get('apply') or {}) if isinstance(args, dict) else {}
                    self.scan(self.resolve(path, args['file'] if isinstance(args, dict) else args),
                              become_on(apply['become']) if 'become' in apply else task_become, task_linux)
            for module in INCLUDE_ROLE_MODULES:
                if module in task:
                    args = task[module] if isinstance(task[module], dict) else {'name': task[module]}
                    apply = args.get('apply') or {}
                    role, tasks_from = str(args.get('name')), str(args.get('tasks_from') or 'main')
                    if '{{' in role + tasks_from:
                        raise AssertionError(f'{path}: cannot resolve role {role} tasks_from {tasks_from}')
                    tasks_from += '' if tasks_from.endswith(('.yml', '.yaml')) else '.yml'
                    self.scan(f'roles/{role}/tasks/{tasks_from}',
                              become_on(apply['become']) if 'become' in apply else task_become, task_linux)
            if task_become and not task_linux:
                self.check(path, task)

    def check(self, path, task):
        name = task.get('name')
        self.rejected += [(path, name, module) for module in sorted(ROOT_REJECTED_MODULES & set(task))]
        words = []
        for module in ROOT_COMMAND_MODULES:
            if module in task:
                args = task[module]
                if isinstance(args, dict) and 'argv' in args:
                    words.append(str(args['argv'][0]))
                    continue
                cmd = args.get('cmd') if isinstance(args, dict) else args
                if cmd is None:
                    cmd = (task.get('args') or {}).get('cmd', '')
                words += shell_command_words(str(cmd))
        for args in task.values():
            if isinstance(args, dict) and isinstance(args.get('validate'), str):
                words += shell_command_words(args['validate'])
        self.commands += [(path, name, word) for word in words]


def site_roles(site):
    """{role: (become, linux)} from site.yml's plays: become from the role entry, else the play (Play 1's play-level
    become); Linux-only when every entry of the role has a Linux-only `when`."""
    roles = {}
    for play in site:
        for entry in play.get('roles', []):
            entry = entry if isinstance(entry, dict) else {'role': entry}
            become = become_on(entry['become']) if 'become' in entry else become_on(play.get('become', False))
            old_become, old_linux = roles.get(entry['role'], (False, True))
            roles[entry['role']] = (old_become or become, old_linux and linux_only(entry.get('when')))
    return roles


def scan_root_commands(site=None):
    """Scan every role's tasks and handlers and common/tasks; roles that site.yml runs only on Linux are out of scope,
    and a role site.yml runs with become starts with it."""
    roles = site_roles(site if site is not None else yaml.safe_load((ROOT / 'site.yml').read_text()))
    linux_roles = {role for role, (_, linux) in roles.items() if linux}
    scan = RootCommandScan()
    entries = (sorted(ROOT.glob('roles/*/tasks/main.yml')) + sorted(ROOT.glob('roles/*/handlers/*.yml'))
               + sorted(ROOT.glob('common/tasks/*.yml')) + sorted(ROOT.glob('roles/*/tasks/*.yml')))
    for file in entries:  # entry points first: an included file is walked with its include sites' become and when
        path = str(file.relative_to(ROOT))
        become, linux = roles.get(path.split('/')[1], (False, False)) if path.startswith('roles/') else (False, False)
        if not any(seen == path for seen, _, _ in scan.seen):
            scan.scan(path, become, linux)
    return scan, linux_roles


class ClaudeTaskTests(unittest.TestCase):
    def test_personal_profile_gets_the_project_mode_exclusion_dir(self):
        """A personal profile without the queue still writes the exclusion list: its directory must be created first."""
        names = ('Ensure ~/.config/claude directory exists', 'Deploy project permission mode exclusions')
        tasks = [production_task('roles/claude/tasks/main.yml', name) for name in names]
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory) / 'home/.config/claude'
            variables = {'profile': 'personal', 'claude_queue_enabled': False, 'claude_project_mode_override': True,
                         'claude_project_mode_exclude': ['/x'], 'claude_runtime_config_dir': str(runtime)}
            results = run_tasks(tasks, variables, check=True)  # a fresh machine's plan: the directory is only simulated
            self.assertFalse(runtime.exists())
            self.assertTrue(results[1].get('failed') is not True or results[1].get('ignored'), results[1])
            run_tasks(tasks, variables)
            self.assertEqual((runtime / 'project-mode-exclude').read_text().splitlines()[1:], ['/x'])
            self.assertEqual(runtime.stat().st_mode & 0o777, 0o700)


@contextlib.contextmanager
def in_flight_collector(home):
    """A previous release, paused after reading private data but before making the cache and publishing."""
    source = Path(home) / '.local/share/laptop-setup/widgets'
    board = Path(home) / '.cache/laptop-setup/widgets/widgets.json'
    source.mkdir(parents=True, exist_ok=True)
    config = source / 'config.json'
    config.write_text('private location and events')
    script = source / 'collect.py'
    script.write_text("""import signal, sys
from pathlib import Path
config, board = map(Path, sys.argv[1:])
private = config.read_text()
signal.signal(signal.SIGTERM, lambda *_: sys.exit(int(config.exists() or not board.exists())))
print('ready', flush=True)
sys.stdin.read()
cache = board.parent / 'cache'
cache.mkdir(parents=True, exist_ok=True)
(cache / 'calendar.json').write_text(private)
board.write_text(private)
""")
    with subprocess.Popen(['python3', '-I', str(script), str(config), str(board)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as job:
        try:
            assert job.stdout.readline().strip() == 'ready'
            yield job
        finally:
            job.communicate(timeout=5)


class WidgetStopTests(unittest.TestCase):
    def test_only_shipped_widget_commands_match(self):
        home = '/home/test.user'
        source = f'{home}/.local/share/laptop-setup/widgets'
        state = f'{home}/.cache/laptop-setup/widgets'
        args = f'{source}/config.json {state}/widgets.json'
        collector = f'{source}/collect.py {args}'
        app = f'{source}/DesktopCalendar.app'
        events = f'events {state}/cache/calendar/calendar-answer.json'
        reader = f'{app}/Contents/MacOS/desktop-calendar {events}'
        python = f'/usr/bin/python3 -I {collector}'
        viewer = f'{home}/.local/bin/desktop-widgets /usr/bin/python3 {collector}'
        mac_workers = [python, f'/usr/bin/open -n -g -j -W {app} --args {events}', reader,
                       reader.replace('cache/calendar/', 'cache/')]
        for system, name, enabled, workers in [
            ('linux', 'Stop the widgets and any collection in progress (sway)', False,
             [python, f'/usr/bin/python3 -I {source}/linux_widgets.py {args}']),
            ('macos', 'Stop any remaining widget processes', False, mac_workers + [viewer]),
            ('macos', 'Stop any remaining widget processes', True, mac_workers),
        ]:
            with self.subTest(system=system, enabled=enabled):
                task = production_task(f'roles/desktop/tasks/{system}_widgets.yml', name)
                # Exercise the rendered POSIX expression without signalling anything.
                pattern = task['ansible.builtin.command']['argv'][-1]
                variables = dict(ansible_facts={'user_dir': home}, desktop_macos_widgets=enabled)
                result, = run_tasks([{'vars': task['vars'], 'ansible.builtin.debug': {'msg': pattern}}], variables)
                others = [f'grep -I {collector}', f'vim {collector}', f'vim {events}', f'vim {python}',
                          python + ' extra', python.replace('test.user', 'testXuser')]
                if enabled:
                    others.append(viewer)
                matches = subprocess.check_output(['grep', '-E', result['msg']], text=True,
                                                  input='\n'.join(workers + others) + '\n')
                self.assertEqual(matches.splitlines(), workers)


class MacTaskTests(unittest.TestCase):
    def test_calendar_cleanup_discards_event_board_only(self):
        tasks = yaml.safe_load((ROOT / 'roles/desktop/tasks/macos_widgets.yml').read_text())
        cleanup = tasks[next(i for i, t in enumerate(tasks) if t['name'].startswith('Deploy the Calendar')) + 1:]
        cleanup = json.loads(json.dumps(cleanup).replace('macos_agent.yml', str(ROOT / 'roles/desktop/tasks/macos_agent.yml')))
        with tempfile.TemporaryDirectory() as home:
            app = Path(home) / '.local/share/laptop-setup/widgets/DesktopCalendar.app'
            app.mkdir(parents=True)
            launchctl = Path(home) / 'launchctl'
            launchctl.write_text(f'#!/bin/sh\n[ "$1" = bootout ] && test -d "{app}" && touch "{home}/stopped"\n')
            # Record a requested viewer restart instead of loading the job.
            run = next(t for t in cleanup if t['name'] == "Run the widgets' LaunchAgent (macOS)")
            run.pop('ansible.builtin.include_tasks')
            run['ansible.builtin.file'] = {'path': f'{home}/restarted', 'state': 'touch'}
            run['when'] = [run['when'], '_desktop_agent_item.reload | bool']
            launchctl.chmod(0o755)
            variables = dict(ansible_facts={'user_dir': home, 'user_uid': os.getuid()}, desktop_macos_widgets=True,
                             desktop_widgets_calendar=False, desktop_macos_agent_prefix='test', _desktop_launchctl=str(launchctl),
                             _desktop_widgets_config={'changed': True})
            state = Path(home) / '.cache/laptop-setup/widgets'
            (state / 'cache/calendar').mkdir(parents=True)
            board = state / 'widgets.json'
            board.write_text(json.dumps({'cards': [{'title': 'Calendar', 'rows': [{'text': 'Dentist'}]}]}))
            (state / 'cache/calendar.json').write_text('Dentist')
            with in_flight_collector(home):
                run_tasks(cleanup, variables)
            self.assertFalse(board.exists())
            self.assertFalse((state / 'cache/calendar.json').exists())
            self.assertFalse((state / 'cache/calendar').exists())
            board.write_text('{"cards": [{"title": "Weather"}]}')
            variables['_desktop_widgets_config']['changed'] = False
            # An interrupted older disable already removed the app and changed config, but left a worker.
            with in_flight_collector(home):
                (app.parent / 'config.json').write_text('{"calendar": false}')
                run_tasks(cleanup, variables)
            self.assertEqual(board.read_text(), '{"cards": [{"title": "Weather"}]}')
            self.assertFalse((state / 'cache/calendar.json').exists())
            self.assertFalse((Path(home) / 'stopped').exists())  # Calendar alone does not unload the viewer
            self.assertFalse(any(r.get('changed') for r in run_tasks(cleanup, variables)))
            self.assertTrue(board.exists())
            # Config already off, but an old board is left: the viewer that holds it must restart.
            board.write_text(json.dumps({'cards': [{'title': 'Calendar', 'rows': [{'text': 'Dentist'}]}]}))
            (Path(home) / 'restarted').unlink(missing_ok=True)
            run_tasks(cleanup, variables)
            self.assertFalse(board.exists())
            self.assertTrue((Path(home) / 'restarted').exists())
            # A full disable must also stop a collector left behind by an asynchronous bootout.
            app.mkdir()
            variables.pop('_desktop_widgets_config')
            board.write_text('{"cards": []}')
            with in_flight_collector(home) as job:
                run_tasks(cleanup, dict(variables, desktop_macos_widgets=False))
            self.assertEqual(job.returncode, 0, 'stop after config removal and before board removal')
            self.assertTrue((Path(home) / 'stopped').exists())
            self.assertFalse(state.exists())

    def test_calendar_repairs_missing_or_non_executable_program(self):
        block = production_task('roles/desktop/tasks/macos_widgets.yml', "Deploy the Calendar card's app (macOS)")
        with tempfile.TemporaryDirectory() as home:
            base = Path(home) / '.local/share/laptop-setup/widgets'
            contents = base / 'DesktopCalendar.app/Contents'
            binary = contents / 'MacOS/desktop-calendar'
            signature = contents / '_CodeSignature/CodeResources'
            signature.parent.mkdir(parents=True)
            copy = next(t for t in block['block'] if 'ansible.builtin.copy' in t)
            copy['ansible.builtin.copy']['src'] = str(ROOT / 'roles/desktop/files/widgets/{{ item.src }}')
            build = next(t for t in block['block'] if t.get('name') == 'Build and sign the Calendar app')
            compile_app, sign = [t['ansible.builtin.command'] for t in build['block'] if 'ansible.builtin.command' in t]
            compile_app['argv'] = ['install', '-m', '0755', '/dev/null', str(binary)]
            sign['argv'] = ['touch', str(signature)]
            variables = dict(ansible_facts={'user_dir': home}, desktop_macos_widgets=True, desktop_widgets_calendar=True)
            run_tasks([block], variables)
            self.assertTrue(signature.exists())
            for failure in (['false'], ['sh', '-c', 'touch "$1"; exit 7', 'sign', str(signature)]):
                binary.unlink()
                sign['argv'] = failure
                with self.assertRaisesRegex(AssertionError, 'non-zero return code'):
                    run_tasks([block], variables)
                self.assertTrue(binary.exists())
                retried = base / 'retried'
                sign['argv'] = ['touch', str(signature), str(retried)]
                run_tasks([block], variables)
                self.assertTrue(retried.exists())
                retried.unlink()
            for damage in ('removed', 'not executable'):
                with self.subTest(damage=damage):
                    if damage == 'removed':
                        binary.unlink()
                    else:
                        binary.touch()
                        binary.chmod(0o600)
                    run_tasks([block], variables)
                    self.assertTrue(os.access(binary, os.X_OK))
            self.assertFalse(any(r['changed'] for r in run_tasks([block], variables)))

    def test_app_bundles_are_copied_with_their_symlinks(self):
        """macOS cp -r follows symlinks: a framework's Versions/Current link would become a directory, breaking the
        bundle's code signature. Every task copying with cp uses -R; on a Mac, the task's own options keep the link."""
        def walk(tasks):
            for task in tasks or []:
                yield task
                for key in ('block', 'rescue', 'always'):
                    yield from walk(task.get(key))

        copies = []
        for path in sorted(ROOT.glob('roles/*/tasks/*.yml')):
            for task in walk(yaml.safe_load(path.read_text())):
                command = task.get('ansible.builtin.command') or task.get('ansible.builtin.shell') or {}
                argv = command.get('argv') if isinstance(command, dict) else None
                if argv and Path(str(argv[0])).name == 'cp':
                    copies.append((f"{path.relative_to(ROOT)}: {task.get('name')}", argv))
                text = command if isinstance(command, str) else command.get('cmd', '') if isinstance(command, dict) else ''
                self.assertNotRegex(text, r'\bcp\s+-[A-Za-z]*r', f'{path}: {task.get("name")}')
        self.assertEqual(len([c for c in copies if 'AeroSpace.app' in c[0]]), 2)  # the user and the sudo copy
        for where, argv in copies:
            options = [a for a in argv[1:] if str(a).startswith('-')]
            self.assertFalse(any('r' in o.lstrip('-') for o in options), f'{where}: {argv}')
            if os.uname().sysname == 'Darwin' and argv[0] == '/bin/cp':
                with tempfile.TemporaryDirectory() as directory:
                    versions = Path(directory) / 'src.app/Contents/Frameworks/F.framework/Versions'
                    (versions / 'A').mkdir(parents=True)
                    (versions / 'A/F').write_text('x\n')
                    (versions / 'Current').symlink_to('A')
                    (Path(directory) / 'dst').mkdir()
                    subprocess.run(['/bin/cp', *options, str(Path(directory) / 'src.app'), str(Path(directory) / 'dst')],
                                   check=True)
                    copied = Path(directory) / 'dst/src.app/Contents/Frameworks/F.framework/Versions/Current'
                    self.assertTrue(copied.is_symlink(), where)

    def test_aerospace_app_is_made_readable_after_each_copy(self):
        """cp -R copies under the run's umask (077 from the dotfiles zshrc): each copy is followed by a chmod of the
        same bundle, as the same user, run only when that copy ran. On a Mac, that cp then chmod under umask 077
        leaves directories and executables 0755 and other files 0644, and the chmod follows no symlink."""
        def lists(node):  # every task list (a file's, a block's), to find the one holding the copies
            if isinstance(node, list):
                yield node
                for item in node:
                    yield from lists(item)
            elif isinstance(node, dict):
                for value in node.values():
                    yield from lists(value)
        tasks = next(lst for lst in lists(yaml.safe_load((ROOT / 'roles/packages/tasks/install_brew.yml').read_text()))
                     if any(isinstance(t, dict) and str(t.get('name', '')).startswith('Install AeroSpace.app to')
                            for t in lst))
        names = [t.get('name') for t in tasks]
        pairs = 0
        for index, task in enumerate(tasks):
            argv = (task.get('ansible.builtin.command') or {}).get('argv') or []
            if argv[:1] != ['/bin/cp']:
                continue
            chmod = tasks[index + 1]
            self.assertEqual(chmod['ansible.builtin.command']['argv'],
                             ['/bin/chmod', '-R', 'u+rwX,go+rX,go-w', '/Applications/AeroSpace.app'], names[index + 1])
            self.assertEqual(argv[-1], '/Applications/')  # the copy lands where the chmod looks
            self.assertEqual(bool(chmod.get('become')), bool(task.get('become')), names[index + 1])
            self.assertEqual(chmod.get('tags'), task.get('tags'), names[index + 1])
            self.assertEqual(chmod['when'], f"{task['register']} is changed", names[index + 1])
            pairs += 1
        self.assertEqual(pairs, 2)
        if os.uname().sysname != 'Darwin':
            return
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            macos = base / 'src/AeroSpace.app/Contents/MacOS'
            macos.mkdir(parents=True)
            (macos / 'AeroSpace').write_text('x\n')
            (macos / 'AeroSpace').chmod(0o755)
            (base / 'src/AeroSpace.app/Contents/Info.plist').write_text('<plist/>\n')
            outside = base / 'outside'
            outside.write_text('secret\n')
            outside.chmod(0o600)
            (base / 'src/AeroSpace.app/Contents/link').symlink_to(outside)
            (base / 'Applications').mkdir()
            copy = next(t for t in tasks if (t.get('ansible.builtin.command') or {}).get('argv', [''])[0] == '/bin/cp')
            options = [a for a in copy['ansible.builtin.command']['argv'][1:] if a.startswith('-')]
            chmod = tasks[tasks.index(copy) + 1]['ansible.builtin.command']['argv']
            app = base / 'Applications/AeroSpace.app'
            subprocess.run(['/bin/sh', '-c', 'umask 077 && "$@"', 'sh', '/bin/cp', *options,
                            str(base / 'src/AeroSpace.app'), str(base / 'Applications')], check=True)
            self.assertEqual(app.stat().st_mode & 0o777, 0o700)  # what the copy alone leaves
            subprocess.run(['/bin/sh', '-c', 'umask 077 && "$@"', 'sh', *chmod[:-1], str(app)], check=True)
            modes = {p.relative_to(app).as_posix(): p.lstat().st_mode & 0o777 for p in [app, *app.rglob('*')]
                     if not p.is_symlink()}
            self.assertEqual(modes, {'.': 0o755, 'Contents': 0o755, 'Contents/MacOS': 0o755,
                                     'Contents/MacOS/AeroSpace': 0o755, 'Contents/Info.plist': 0o644})
            self.assertEqual(outside.stat().st_mode & 0o777, 0o600)  # the link's target is untouched

    def test_queue_units_pass_custom_map_to_poller(self):
        import plistlib
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        env.filters['regex_replace'] = lambda value, pattern, repl='': re.sub(pattern, repl, value)
        with tempfile.TemporaryDirectory() as name:
            home = Path(name)
            runtime = home / '.claude-alt'
            runtime.mkdir()
            (runtime / 'queue-repos.conf').touch()
            for tool in ('gh', 'gitleaks', 'flock', 'timeout'):
                (home / tool).write_text('#!/bin/sh\nexit 0\n')
                (home / tool).chmod(0o700)
            variables = yaml.safe_load((ROOT / 'roles/claude/defaults/main.yml').read_text())
            variables.update(ansible_facts={'user_dir': name}, ansible_managed='test', claude_queue_repo='u/tasks',
                             claude_queue_host_label='host', claude_queue_allowed_authors=['u'], dotfiles_github_user='u',
                             dotfiles_homebrew_prefix='/opt/homebrew', claude_runtime_config_dir=str(runtime))
            for kind in ('service', 'plist'):
                with self.subTest(kind=kind):
                    text = env.from_string((ROOT / f'roles/claude/templates/claude-queue.{kind}.j2').read_text()).render(variables)
                    values = (plistlib.loads(text.encode())['EnvironmentVariables'] if kind == 'plist' else
                              dict(line[12:].strip('"').split('=', 1) for line in text.splitlines() if line.startswith('Environment=')))
                    poller = ROOT / 'roles/claude/files/claude-queue-poller.sh'
                    result = subprocess.run(['bash', poller], env={**values, 'HOME': name, 'XDG_RUNTIME_DIR': name,
                                            'CLAUDE_QUEUE_LOG_DIR': name, 'PATH': name + ':' + os.environ['PATH']},
                                            cwd=name, capture_output=True, text=True, timeout=20)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(values['CLAUDE_QUEUE_REPO_CONFIG'], str(runtime / 'queue-repos.conf'))

    def test_claude_queue_job_is_not_throttled_as_background(self):
        """The queue poller runs real agent work under a timeout: launchd's Background type would throttle it."""
        import plistlib
        env = jinja2.Environment(undefined=jinja2.StrictUndefined, autoescape=False)
        env.filters['regex_replace'] = lambda value, pattern, repl='': re.sub(pattern, repl, value)
        text = env.from_string((ROOT / 'roles/claude/templates/claude-queue.plist.j2').read_text()).render(
            ansible_facts={'user_dir': '/Users/u'}, ansible_managed='test', claude_bin_path='/Users/u/.local/bin/claude',
            claude_log_dir='/Users/u/.local/state/claude/logs', claude_queue_allowed_authors=['u'],
            claude_queue_config_dir='/Users/u/.config/claude', claude_queue_host_label='mac',
            claude_runtime_config_dir='/Users/u/.claude-alt',
            claude_queue_max_issues_per_run=5, claude_queue_max_turns=50, claude_queue_poll_interval_sec=120,
            claude_queue_poller_path='/Users/u/.local/bin/claude-queue-poller', claude_queue_repo='u/tasks',
            claude_queue_timeout=1800, dotfiles_github_user='u', dotfiles_homebrew_prefix='/opt/homebrew')
        self.assertEqual(plistlib.loads(text.encode())['ProcessType'], 'Standard')

    def test_jobs_whose_children_outlive_them_are_not_throttled_as_background(self):
        """The tmux server a restart starts holds every later agent, and a tick's runs work under a time limit: both keep the job's
        class, and launchd's Background would throttle them. delegate-cron's low priority is the systemd unit's own."""
        import plistlib
        for name, low in (('agentd-restart', (None, None)), ('delegate-cron', (15, True))):
            text = jinja2.Environment(undefined=jinja2.StrictUndefined, autoescape=False).from_string(
                (ROOT / f'roles/claude/templates/{name}.plist.j2').read_text()).render(
                ansible_facts={'user_dir': '/Users/u'}, ansible_managed='test', dotfiles_github_user='u')
            plist = plistlib.loads(text.encode())
            self.assertEqual((plist['AbandonProcessGroup'], plist['ProcessType']), (True, 'Standard'), name)
            self.assertEqual((plist.get('Nice'), plist.get('LowPriorityIO')), low, name)

    def test_launchd_plist_values_escape_xml_metacharacters(self):
        """Dynamic plist strings remain valid XML when a path or label contains XML metacharacters."""
        import plistlib
        env = jinja2.Environment(undefined=jinja2.StrictUndefined, autoescape=False)
        env.filters['regex_replace'] = lambda value, pattern, repl='': re.sub(pattern, repl, value)
        env.filters['bool'] = lambda value: bool(value)
        common = {'ansible_facts': {'user_dir': '/Users/A&B <u>'}, 'ansible_managed': 'test & <managed>'}
        cases = {
            'roles/claude/templates/agent-getty.plist.j2': {**common, '_launchd_label': 'getty-codex-personal',
                'dotfiles_github_user': 'u&x'},
            'roles/claude/templates/claude-queue.plist.j2': {**common, 'dotfiles_github_user': 'u',
                'dotfiles_homebrew_prefix': '/opt/homebrew', 'claude_queue_poller_path': '/a&b',
                'claude_queue_poll_interval_sec': 60, 'claude_queue_repo': 'u/tasks', 'claude_bin_path': '/claude',
                'claude_runtime_config_dir': '/runtime&dir', 'claude_queue_config_dir': '/config', 'claude_queue_max_turns': 5, 'claude_queue_timeout': 60,
                'claude_queue_host_label': 'h', 'claude_queue_max_issues_per_run': 1, 'claude_log_dir': '/logs',
                'claude_queue_allowed_authors': []},
            'roles/common/templates/launchd-launcher.plist.j2': common,
            'roles/containers/templates/podman-machine.plist.j2': {**common,
                'containers_macos_machine_label': 'com.example.podman',
                'containers_macos_machine_ensure_script': '/a&b', 'dotfiles_homebrew_prefix': '/opt/homebrew',
                '_containers_tmpdir': {'stdout': '/tmp/a&b'}, 'containers_macos_machine_check_seconds': 60},
            'roles/desktop/templates/macos-launch-agent.plist.j2': {**common,
                '_desktop_agent': {'label': 'a&b', 'args': ['/a&b'], 'name': 'a&b'},
                'dotfiles_homebrew_prefix': '/opt/homebrew'},
            'roles/desktop/templates/sshd-launchd.plist.j2': {**common, 'desktop_macos_sshd_label': 'a&b',
                'desktop_macos_ssh_port': 22},
            'roles/dotfiles/templates/ssh-agent.plist.j2': {**common, 'dotfiles_ssh_agent_label': 'a&b',
                'dotfiles_homebrew_prefix': '/opt/homebrew', 'dotfiles_ssh_agent_timeout': 60},
            'roles/dotfiles/templates/ssh-auth-sock.plist.j2': {**common, 'dotfiles_ssh_agent_label': 'a&b',
                'dotfiles_macos_launchd_gnu_tools': False},
        }
        for source, variables in cases.items():
            with self.subTest(source=source):
                rendered = env.from_string((ROOT / source).read_text()).render(**variables)
                plistlib.loads(rendered.encode())

    def test_stale_mosh_server_entries_are_removed(self):
        """Older Cellar paths of mosh-server go; the current one and other programs stay."""
        task = production_task('roles/desktop/tasks/main.yml', 'Remove stale mosh-server entries from the macOS firewall')
        argv = task.pop('ansible.builtin.command')['argv']
        self.assertEqual(argv[:2], ['/usr/libexec/ApplicationFirewall/socketfilterfw', '--remove'])
        for key in ('become', 'tags', 'changed_when'):
            task.pop(key, None)
        task['ansible.builtin.debug'] = {'msg': argv[2]}
        current = '/opt/homebrew/Cellar/mosh/1.4.0_32/bin/mosh-server'
        old = '/opt/homebrew/Cellar/mosh/1.4.0_31/bin/mosh-server'
        listing = (f'ALF: total number of apps = 4\n\n1 : /Applications/Tailscale.app \n \t (Allow incoming connections)\n\n'
                   f'2 : {old} \n \t (Allow incoming connections)\n\n3 : {current} \n \t (Allow incoming connections)\n\n'
                   f'4 : /opt/homebrew/Cellar/mosh-extra/1/bin/mosh-server \n \t (Allow incoming connections)\n')
        results = run_tasks([task], {
            'is_macos': True, 'desktop_macos_firewall_allow': ['/opt/homebrew/bin/mosh-server'],
            '_desktop_fw_apps': {'stdout': listing}, '_desktop_fw_allow_paths': {'results': [{'rc': 0, 'stdout': current}]}})
        self.assertEqual([r['msg'] for r in results[0]['results']], [old])

    def test_docker_shim_preserves_custom_commands_and_links(self):
        tasks = yaml.safe_load((ROOT / 'roles/containers/tasks/macos-docker.yml').read_text())
        with tempfile.TemporaryDirectory() as directory:
            docker = Path(directory) / '.local/bin/docker'
            docker.parent.mkdir(parents=True)
            values = {'ansible_facts': {'user_dir': directory}, 'containers_podman_bin': '/bin/sh',
                      'containers_macos_machine_enabled': True, 'containers_macos_docker_shim': True,
                      '_containers_real_docker': {'results': []}}
            custom = '#!/bin/sh\necho custom\n'
            docker.write_text(custom)
            docker.chmod(0o755)
            run_tasks(tasks[1:], values)  # no installed Docker
            self.assertEqual(docker.read_text(), custom)
            docker.unlink()
            docker.symlink_to('missing')
            run_tasks(tasks[1:], values)
            self.assertTrue(docker.is_symlink())
            docker.unlink()
            run_tasks(tasks[1:], values)
            self.assertIn('Managed by laptop-setup', docker.read_text())
            run_tasks(tasks[1:], dict(values, containers_macos_docker_shim=False))
            self.assertFalse(docker.exists())

    def test_unsigned_policy_scopes_are_validated_before_rendering(self):
        tasks = yaml.safe_load((ROOT / 'roles/containers/tasks/main.yml').read_text())
        tasks = [t for t in tasks if t.get('name', '').startswith(('Validate unsigned registry', 'Deploy container image pull'))]
        with tempfile.TemporaryDirectory() as directory:
            tasks[-1]['ansible.builtin.template']['src'] = str(ROOT / 'roles/containers/templates/policy.json.j2')
            variables = {'containers_config_dir': directory, 'containers_policy_enabled': True, 'is_linux': True,
                         'is_dnf': True, 'containers_policy_rh_gpg_key': '/key'}
            policy = Path(directory) / 'policy.json'
            for bad in ['*', '', 'bad host', 'host/', 'host:abc', 'host:65536', 'registry.redhat.io', 'registry.access.redhat.com']:
                with self.subTest(bad):
                    with self.assertRaisesRegex(AssertionError, 'unsigned registry'):
                        run_tasks(tasks, dict(variables, containers_policy_unsigned_registries=[bad]))
                    self.assertFalse(policy.exists())
            good = 'registry.example.org:5000/team'
            run_tasks(tasks, dict(variables, containers_policy_unsigned_registries=[good]))
            self.assertIn(good, json.loads(policy.read_text())['transports']['docker'])

    def test_docker_shim_needs_podman_and_no_runnable_docker(self):
        task = production_task('roles/containers/tasks/macos-docker.yml', 'Decide whether the docker shim is wanted (macOS)')
        podman = {'exists': True, 'executable': True}
        dangling = {'exists': False}  # follow: true on a link to nowhere
        for docker, podman_stat, wanted in [([dangling], podman, True), ([{'exists': True, 'executable': False}], podman, True),
                                            ([dangling, {'exists': True, 'executable': True}], podman, False),
                                            ([dangling], {'exists': False}, False),
                                            ([dangling], {'exists': True, 'executable': False}, False),
                                            # stat failed (failed_when: false; e.g. a root-only /usr/local/bin): no stat key
                                            ([None, dangling], podman, True),
                                            ([None, {'exists': True, 'executable': True}], podman, False)]:
            with self.subTest(docker=docker, podman=podman_stat):
                results = run_tasks([task, {'ansible.builtin.debug': {'var': '_containers_docker_shim_wanted'}}], {
                    'containers_macos_docker_shim': True, 'containers_macos_machine_enabled': True,
                    '_containers_podman_bin_stat': {'stat': podman_stat},
                    '_containers_real_docker': {'results': [{'msg': 'Permission denied'} if stat is None else {'stat': stat}
                                                            for stat in docker]}})
                self.assertEqual(results[1]['_containers_docker_shim_wanted'], wanted)

    def test_macos_sshd_reload_survives_its_session(self):
        """bootout ends the sessions the job started: bootout and bootstrap run as one detached async job."""
        names = ('Reload the changed sshd launchd job, detached (macOS)', 'Wait for the sshd launchd job reload (macOS)')
        tasks = [production_task('roles/desktop/tasks/main.yml', name) for name in names]
        reload_task, wait = tasks
        self.assertEqual((reload_task['async'] > 0, reload_task['poll']), (True, 0))
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            # bootstrap fails twice ("Bootstrap failed: 5" while launchd tears the old job down), then loads it
            (d / 'launchctl').write_text('#!/bin/sh\necho "$*" >> "$0.log"\n'
                                         '[ "$1" != bootstrap ] || [ "$(grep -c ^bootstrap "$0.log")" -gt 2 ] || exit 5\n')
            (d / 'launchctl').chmod(0o755)
            shell = reload_task['ansible.builtin.shell']
            shell['cmd'] = shell['cmd'].replace('/bin/launchctl', str(d / 'launchctl'))
            for task in tasks:
                task.pop('when')
            results = run_tasks(tasks, {'desktop_macos_sshd_label': 'com.example.sshd'})
            self.assertTrue(results[1]['finished'])
            self.assertEqual(results[1]['rc'], 0)
            self.assertEqual((d / 'launchctl.log').read_text().splitlines(),
                             ['bootout system/com.example.sshd'] + ['bootstrap system /Library/LaunchDaemons/com.example.sshd.plist'] * 3)

    def test_macos_sshd_keeps_only_the_algorithms_this_mac_supports(self):
        tasks = [production_task('roles/desktop/tasks/main.yml', name) for name in (
            'Keep the sshd algorithms this Mac supports (macOS)',
            'Check each sshd algorithm list keeps a supported algorithm (macOS)')]
        group_vars = yaml.safe_load((ROOT / 'group_vars/all/vars.yml').read_text())
        variables = {k: group_vars[k] for k in ('ssh_kex_algorithms', 'ssh_ciphers', 'ssh_macs', 'ssh_host_key_algorithms',
                                                'ssh_pubkey_accepted_algorithms')}
        # /usr/bin/ssh -Q of an OpenSSH before 9.9: no ML-KEM, and its own order
        supported = {'KexAlgorithms': ['ecdh-sha2-nistp521', 'curve25519-sha256', 'sntrup761x25519-sha512'],
                     'Ciphers': ['aes256-gcm@openssh.com', 'chacha20-poly1305@openssh.com'],
                     'MACs': ['hmac-sha2-256-etm@openssh.com', 'hmac-sha2-512-etm@openssh.com'],
                     'HostKeyAlgorithms': ['ssh-rsa', 'ssh-ed25519'],
                     'PubkeyAcceptedAlgorithms': ['ssh-ed25519', 'sk-ssh-ed25519@openssh.com', 'ssh-rsa']}

        def run(supported):
            return run_tasks(tasks + [{'ansible.builtin.debug': {'var': '_desktop_sshd_algorithms'}}], dict(
                variables, _desktop_ssh_supported={'results': [{'item': k, 'stdout_lines': v} for k, v in supported.items()]}))
        kept = run(supported)[-1]['_desktop_sshd_algorithms']
        self.assertEqual(kept['KexAlgorithms'], ['sntrup761x25519-sha512', 'curve25519-sha256', 'ecdh-sha2-nistp521'])
        self.assertEqual(kept['Ciphers'], variables['ssh_ciphers'].split(','))  # the group_vars order, not ssh's
        self.assertEqual(kept['HostKeyAlgorithms'], ['ssh-ed25519'])
        self.assertEqual(kept['PubkeyAcceptedAlgorithms'], ['ssh-ed25519', 'sk-ssh-ed25519@openssh.com'])
        with self.assertRaisesRegex(AssertionError, 'supports none of the configured MACs'):
            run(dict(supported, MACs=['hmac-sha1']))

    def test_macos_sshd_effective_settings_must_be_key_only(self):
        """sshd -T sample output (lowercase keys, one per line, one allowusers line per entry): every one of the three
        settings must be there, and the allowusers lines are exactly user@<range>, for every probe address."""
        good = ('port 22\npasswordauthentication no\nkbdinteractiveauthentication no\npubkeyauthentication yes\n'
                'authenticationmethods publickey\nallowusers u@100.64.0.0/10\nallowusers u@fd7a:115c:a1e0::/48\n')
        sshd_effective_check(good)
        for wrong in ('passwordauthentication yes', 'kbdinteractiveauthentication yes', 'authenticationmethods any',
                      'authenticationmethods publickey,password'):
            key = wrong.split()[0]
            text = '\n'.join(wrong if line.startswith(key + ' ') else line for line in good.splitlines())
            # a tailnet login, only one from outside it (a Match Address block), or only the last IPv6 probe
            for outputs in ([text], [good, text], [good] * (len(SSHD_PROBE_ADDRESSES) - 1) + [text]):
                with self.subTest(wrong, failing=len(outputs) - 1):
                    with self.assertRaisesRegex(AssertionError, f'from {SSHD_PROBE_ADDRESSES[len(outputs) - 1]} .*shows .*{wrong}'):
                        sshd_effective_check(*outputs)
        with self.assertRaisesRegex(AssertionError, 'must Include'):
            sshd_effective_check('passwordauthentication no\nkbdinteractiveauthentication no\n')
        allow = 'allowusers u@100.64.0.0/10\nallowusers u@fd7a:115c:a1e0::/48\n'
        for name, users in [('any user', allow + 'allowusers *\n'), ('only a pattern', 'allowusers *\n'),
                            ('another user', allow + 'allowusers other@100.64.0.0/10\n'),
                            ('any address', 'allowusers u\n'), ('a range missing', 'allowusers u@100.64.0.0/10\n'),
                            ('a wider range', allow.replace('/10', '/8')), ('none', '')]:
            text = good.replace(allow, users)
            for outputs in ([text], [good, text], [good] * (len(SSHD_PROBE_ADDRESSES) - 1) + [text]):
                with self.subTest(name, failing=len(outputs) - 1):
                    with self.assertRaisesRegex(AssertionError, 'allowusers'):
                        sshd_effective_check(*outputs)
        # the configured ranges, as written, in any order
        sshd_effective_check(good.replace(allow, 'allowusers u@fd7a:115c:a1e0::/48\nallowusers u@100.64.0.0/10\n'))
        sshd_effective_check(good.replace(allow, 'allowusers u@10.0.0.0/8\n'), allow_from=['10.0.0.0/8'])
        with self.assertRaisesRegex(AssertionError, 'as root shows'):
            sshd_effective_check(good.replace('allowusers u@', 'allowusers root@'), user='root')
        # it runs before the job is deployed and (re)loaded, after the drop-in and sshd -t
        tasks = yaml.safe_load((ROOT / 'roles/desktop/tasks/main.yml').read_text())
        block = next(t for t in tasks if t.get('name') == 'Apply the sshd login policy and start sshd (macOS)')
        names = [t['name'] for t in block['block']]
        read = names.index('Read the effective sshd settings for a tailnet and an outside login (macOS)')
        self.assertLess(names.index('Validate the sshd configuration (macOS)'), read)
        self.assertEqual(names[read + 1], 'Check the effective sshd settings are key-only and this user only (macOS)')
        self.assertLess(read + 1, names.index('Deploy the sshd launchd job on the SSH port (macOS)'))
        self.assertEqual(block['block'][read]['ansible.builtin.command']['argv'][:3], ['/usr/sbin/sshd', '-T', '-C'])
        self.assertEqual(block['block'][read]['loop'], SSHD_PROBE_ADDRESSES)

    def test_macos_sshd_probe_asks_for_the_real_user(self):
        """sshd -T -C user= is the gathered login user (Play 2 gathers facts without become), never root: the block's
        become does not change ansible_facts['user_id'], and the drop-in's AllowUsers names the same user."""
        read = production_task('roles/desktop/tasks/main.yml',
                               'Read the effective sshd settings for a tailnet and an outside login (macOS)')
        argv = read.pop('ansible.builtin.command')['argv']
        self.assertEqual(argv[3], "user={{ ansible_facts['user_id'] }},addr={{ item }},host=x")
        template = (ROOT / 'roles/desktop/templates/sshd-macos.conf.j2').read_text()
        self.assertIn("{{ ansible_facts['user_id'] }}@{{ net }}", template)
        read.pop('register')
        read['ansible.builtin.debug'] = {'msg': argv[3]}
        results = run_tasks([read], {'ansible_facts': {'user_id': 'alice'}})[0]['results']
        self.assertEqual([r['msg'] for r in results], [f'user=alice,addr={a},host=x' for a in SSHD_PROBE_ADDRESSES])
        play = next(p for p in yaml.safe_load((ROOT / 'site.yml').read_text())
                    if any(isinstance(r, dict) and r.get('role') == 'desktop' for r in p.get('roles', [])))
        self.assertIs(play['become'], False)
        self.assertIs(play['gather_facts'], True)

    def test_macos_ssh_allow_from_entries_must_be_cidrs(self):
        task = production_task('roles/desktop/tasks/main.yml', 'Check the sshd tailnet ranges are CIDRs (macOS)')
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        names = [t.get('name') for t in yaml.safe_load((ROOT / 'roles/desktop/tasks/main.yml').read_text())]
        self.assertLess(names.index(task['name']), names.index('Apply the sshd login policy and start sshd (macOS)'))

        def check(value):
            run_tasks([task], {'is_macos': True, 'desktop_macos_remote_login': True, 'desktop_macos_ssh_allow_from': value})
        check(defaults['desktop_macos_ssh_allow_from'])
        check(['10.0.0.0/8', '192.168.1.7/32', '0.0.0.0/0', '255.249.199.100/32', '::1/128', 'FD7A:115C:A1E0::/48',
               '2001:db8::/32', '::/0', 'fd7a::/48', '1:2:3:4:5:6:7:8/64', '1:2:3:4:5:6:7::/64', '::2:3:4:5:6:7:8/64',
               '1::8/128', '1:2::7:8/64', 'abcd:ef01::/0'])
        for bad in (['100.64.0.0'], ['100.64.0.0/10 10.0.0.0/8'], ['100.64.0.0/10\nMatch all'], ['100.64.0.0/10\n'],
                    ['all'], ['*'], ['256.1.1.1/8'], ['100.64.0.0/33'], ['fd7a::/129'], ['fd7a::'], ['fd7a::g/48'],
                    [' 100.64.0.0/10'], ['100.64.0.0/10', '!10.0.0.0/8'], [10], '100.64.0.0/10', [],
                    [':/0'], [':::::/1'], ['1:2:3:4:5:6:7:8:9:10/64'], ['1:2:3:4:5:6:7:8:9/64'], ['1:2:3:4:5:6:7/64'],
                    ['1::2::3/64'], [':::/0'], ['1:::2/64'], ['12345::/16'], ['1:2:3:4:5:6:7:8::/64'], ['::1:2:3:4:5:6:7:8/64'],
                    ['fd7a:/48'], [':fd7a::/48'], ['fd7a::/048'], ['::ffff:1.2.3.4/96'], ['010.0.0.0/8'], ['1.2.3/24'],
                    ['1.2.3.4/032'], ['1.2.3.4.5/8']):
            with self.subTest(bad=bad), self.assertRaisesRegex(AssertionError, 'must be a non-empty list of CIDRs'):
                check(bad)

    def test_root_commands_are_system_paths(self):
        """sudo keeps /opt/homebrew/bin first on PATH on a Mac: a bare name under become would run a user-writable binary
        (Homebrew's ssh-keygen also writes host keys to its own etc/, which Apple's sshd never reads)."""
        # tailscaled installs itself as the system daemon: running the Homebrew binary as root is the point
        allowed = {'{{ dotfiles_homebrew_prefix }}/bin/tailscaled'}
        scan, linux_roles = scan_root_commands()
        self.assertEqual(linux_roles, {'system', 'repos_dnf', 'distrobox'})  # site.yml runs these only on Linux
        # LINUX_TERM trusts this name: it must keep ANDing is_linux
        definition = production_task('roles/packages/tasks/main.yml', 'Set Linux x86 work binary install fact')
        self.assertIn('and is_linux', definition['ansible.builtin.set_fact']['_packages_linux_x86_work'])
        self.assertEqual(scan.rejected, [])
        for path, name, command in scan.commands:
            self.assertTrue(command.startswith('/') or command in allowed, f'{path}: {name}: {command}')
        checked = {command for _, _, command in scan.commands}
        for command in ('/usr/bin/ssh-keygen', '/usr/sbin/sshd', '/bin/launchctl', '/usr/bin/pmset', '/bin/cp',
                        '/usr/libexec/ApplicationFirewall/socketfilterfw', '/usr/bin/true'):
            self.assertIn(command, checked)  # the walk reaches the remote-access, power, AeroSpace and probe tasks

    def test_root_command_scan_catches_bare_names(self):
        """Mutation checks: a bare name in each form the scan reads is reported; Linux-only and non-root ones are not."""
        def found(tasks, files=None):
            scan = RootCommandScan(load=lambda path: (files or {})[path])
            scan.walk('roles/x/tasks/main.yml', tasks, False, False)
            return [command for _, _, command in scan.commands if not command.startswith('/')], scan.rejected

        root = {'become': True}
        shell = lambda cmd: [dict(root, **{'ansible.builtin.shell': {'cmd': cmd}})]
        for cmd in ('launchctl list', '/bin/true\nlaunchctl list', '/bin/true; launchctl list', '/bin/true && launchctl list',
                    '/bin/true || launchctl list', '/bin/true | launchctl list', '/bin/true & launchctl list',
                    '/bin/echo "$(launchctl list)"', '/bin/echo `launchctl list`', 'FOO=1 BAR="a b" launchctl list',
                    'if launchctl list; then /bin/true; fi', 'until launchctl list; do /bin/sleep 1; done',
                    '/bin/true 2>&1 | launchctl list', '{{ some_bin }} list', '/bin/echo {{ x | quote }}; launchctl list',
                    '"$cmd" list', 'exec launchctl list', '! launchctl list'):
            with self.subTest(cmd=cmd):
                self.assertEqual(len(found(shell(cmd))[0]), 1, cmd)
        self.assertEqual(found([dict(root, **{'ansible.builtin.shell': 'launchctl list'})])[0], ['launchctl'])
        self.assertEqual(found([dict(root, **{'ansible.builtin.command': 'launchctl list'})])[0], ['launchctl'])
        self.assertEqual(found([dict(root, **{'ansible.builtin.command': {'argv': ['launchctl', 'list']}})])[0], ['launchctl'])
        self.assertEqual(found([dict(root, **{'ansible.builtin.command': None, 'args': {'cmd': 'launchctl list'}})])[0],
                         ['launchctl'])
        self.assertEqual(found([dict(root, **{'ansible.builtin.template': {'src': 'a', 'dest': 'b',
                                                                            'validate': 'sshd -t -f %s'}})])[0], ['sshd'])
        for module in ('raw', 'script', 'command', 'shell', 'ansible.builtin.raw', 'ansible.builtin.script'):
            with self.subTest(module=module):
                self.assertEqual([m for _, _, m in found([dict(root, **{module: '/bin/ls'})])[1]], [module])
        # become from a block, an include site or include_tasks apply
        bare = {'ansible.builtin.command': {'argv': ['launchctl']}}
        self.assertEqual(found([dict(root, block=[bare])])[0], ['launchctl'])
        self.assertEqual(found([{'become': True, 'block': [{'block': [bare]}], 'rescue': [bare]}])[0], ['launchctl'] * 2)
        files = {'roles/x/tasks/sub.yml': [bare]}
        self.assertEqual(found([dict(root, **{'ansible.builtin.import_tasks': 'sub.yml'})], files)[0], ['launchctl'])
        self.assertEqual(found([{'ansible.builtin.include_tasks': {'file': 'sub.yml', 'apply': {'become': True}}}],
                               files)[0], ['launchctl'])
        # not reported: no become, become: false inside a become block, Linux-only (task, block or include site)
        self.assertEqual(found([bare])[0], [])
        self.assertEqual(found([dict(root, block=[dict(bare, become=False)])])[0], [])
        for when in ('is_linux', ['is_macos | default(false) or true', 'is_dnf | bool'], "ansible_facts['system'] == 'Linux'",
                     "ansible_facts['system'] | default('Linux') == 'Linux' and x", 'is_apt', 'not is_macos'):
            with self.subTest(when=when):
                self.assertEqual(found([dict(root, when=when, **bare)])[0], [])
                self.assertEqual(found([dict(root, when=when, block=[bare])])[0], [])
                self.assertEqual(found([dict(root, when=when, **{'ansible.builtin.import_tasks': 'sub.yml'})], files)[0], [])
        # a Linux term ORed with anything else does not limit the task
        for when in ('is_linux or is_macos', 'is_macos', "ansible_facts['system'] == 'Darwin'", 'not is_linux'):
            with self.subTest(when=when):
                self.assertEqual(found([dict(root, when=when, **bare)])[0], ['launchctl'])
        # become fails closed: anything not clearly false is root, on a task, a block or include_tasks apply
        for value in (True, 'True', 'yes', 'on', 1, '{{ needs_root }}', "{{ x | default(false) }}", None, 'maybe'):
            with self.subTest(become=value):
                self.assertEqual(found([dict(bare, become=value)])[0], ['launchctl'])
                self.assertEqual(found([{'become': value, 'block': [bare]}])[0], ['launchctl'])
                self.assertEqual(found([{'ansible.builtin.include_tasks': {'file': 'sub.yml', 'apply': {'become': value}}}],
                                       files)[0], ['launchctl'])
        for value in (False, 'false', 'False', 'no', 'NO', 'off', 0, '0', 'n'):
            with self.subTest(become=value):
                self.assertEqual(found([dict(bare, become=value)])[0], [])
                self.assertEqual(found([dict(root, block=[dict(bare, become=value)])])[0], [])
        # include_role and import_role: tasks_from, apply, the include site's become and when
        files = {'roles/y/tasks/main.yml': [bare], 'roles/y/tasks/other.yml': [{'ansible.builtin.shell': 'killall x'}]}
        for module in INCLUDE_ROLE_MODULES:
            with self.subTest(module=module):
                self.assertEqual(found([dict(root, **{module: {'name': 'y'}})], files)[0], ['launchctl'])
                self.assertEqual(found([dict(root, **{module: {'name': 'y', 'tasks_from': 'other'}})], files)[0], ['killall'])
                self.assertEqual(found([{module: {'name': 'y'}}], files)[0], [])
                self.assertEqual(found([dict(root, when='is_linux', **{module: {'name': 'y'}})], files)[0], [])
                with self.assertRaisesRegex(AssertionError, 'cannot resolve role'):
                    found([dict(root, **{module: {'name': '{{ role_name_var }}'}})], files)
        self.assertEqual(found([{'ansible.builtin.include_role': {'name': 'y', 'apply': {'become': True}}}], files)[0],
                         ['launchctl'])
        self.assertEqual(found([dict(root, **{'ansible.builtin.include_role': 'y'})], files)[0], ['launchctl'])

    def test_root_command_scan_follows_site_role_become(self):
        """A role site.yml runs with become (on the role, or from the play) is scanned as root; Linux-only only when
        every entry of the role is."""
        roles = site_roles([{'become': True, 'roles': [{'role': 'a'}, {'role': 'b', 'become': False}]},
                            {'roles': ['c', {'role': 'd', 'become': '{{ x }}'}, {'role': 'e', 'when': 'is_linux'},
                                       {'role': 'f', 'when': 'is_linux', 'become': 'True'}, {'role': 'f'}]}])
        self.assertEqual(roles, {'a': (True, False), 'b': (False, False), 'c': (False, False), 'd': (True, False),
                                 'e': (False, True), 'f': (True, False)})
        site = yaml.safe_load((ROOT / 'site.yml').read_text())
        bare = lambda scan: sorted({c for _, _, c in scan.commands if not c.startswith('/') and '{{' not in c})
        self.assertEqual(bare(scan_root_commands(site)[0]), [])
        for play in site:
            for entry in play.get('roles', []):
                if entry['role'] == 'desktop':
                    entry['become'] = True
        self.assertIn('killall', bare(scan_root_commands(site)[0]))  # the desktop role's non-root tasks


def find_task(tasks, name):
    """The task called name in a task list, looking inside blocks."""
    for task in tasks:
        if task.get('name') == name:
            return task
        for key in ('block', 'rescue', 'always'):
            found = find_task(task.get(key) or [], name)
            if found:
                return found
    return None


class YesNoOptionTests(unittest.TestCase):
    """An unquoted yes/no/true/false/on/off in config.yml is a YAML boolean. Options that take yes/no words must be
    written as the word (not Python's True/False), and their asserts must take booleans and refuse other words."""

    # Unquoted, as config.yml has them (YAML 1.1: all booleans), then quoted strings
    CASES = """cases:
  - {id: u_yes, value: yes, want: 'yes'}
  - {id: u_no, value: no, want: 'no'}
  - {id: u_true, value: true, want: 'yes'}
  - {id: u_false, value: false, want: 'no'}
  - {id: u_on, value: on, want: 'yes'}
  - {id: u_off, value: off, want: 'no'}
  - {id: u_cap, value: No, want: 'no'}
  - {id: q_yes, value: 'yes', want: 'yes'}
  - {id: q_no, value: "no", want: 'no'}
"""
    # option: (file, render via, {var: line prefix}, extra quoted words it takes as (value, written as),
    #          asserting task (file, name))
    OPTIONS = {
        'llmnr': ('roles/system/tasks/dns_over_tls.yml', 'copy', {
            'system_resolved_llmnr': 'LLMNR=', 'system_resolved_multicast_dns': 'MulticastDNS='},
            [('resolve', 'resolve'), ('Resolve', 'resolve'), ('YES', 'yes')],  # resolved takes lowercase resolve only
            ('common/tasks/pre_flight_checks.yml',
             'Assert system_resolved_llmnr and system_resolved_multicast_dns are valid enums')),
        'coredump': ('roles/system/templates/coredump.conf.j2', 'template', {'system_coredump_compress': 'Compress='},
                     [], ('roles/system/tasks/coredumps.yml', 'Assert system_coredump_compress is a boolean')),
        'journald': ('roles/system/templates/journald-99-hardening.conf.j2', 'template',
                     {'system_journald_compress': 'Compress='},
                     [('8K', '8K'), ('512', '512'), ('8B', '8B'), ('1.5M', '1.5M'), ('TRUE', 'TRUE')],
                     ('roles/system/tasks/journald.yml', 'Assert system_journald_compress is a boolean or a size')),
        'sshd_agent': ('roles/system/templates/sshd-hardening.conf.j2', 'template',
                       {'system_ssh_allow_agent_forwarding': 'AllowAgentForwarding '}, [],
                       ('roles/system/tasks/main.yml', 'Assert system_ssh_allow_agent_forwarding is a recognised sshd value')),
        'sshd_tcp': ('roles/system/templates/sshd-hardening.conf.j2', 'template',
                     {'system_ssh_allow_tcp_forwarding': 'AllowTcpForwarding '}, [('local', 'local')],
                     ('roles/system/tasks/main.yml', 'Assert system_ssh_allow_tcp_forwarding is a recognised sshd value')),
        'macos_sshd': ('roles/desktop/templates/sshd-macos.conf.j2', 'template', {
            'desktop_macos_ssh_allow_agent_forwarding': 'AllowAgentForwarding ',
            'desktop_macos_ssh_allow_tcp_forwarding': 'AllowTcpForwarding '}, [],
            ('roles/desktop/tasks/main.yml', 'Check the sshd forwarding settings are sshd words (macOS)')),
        # the macOS settings default to the Linux ones: a boolean set there reaches the Mac's drop-in
        'macos_inherit': ('roles/desktop/templates/sshd-macos.conf.j2', 'template', {
            'system_ssh_allow_agent_forwarding': 'AllowAgentForwarding ',
            'system_ssh_allow_tcp_forwarding': 'AllowTcpForwarding '}, [], None),
        # sway's focus_follows_mouse takes yes, no or always; '' (the default) leaves it out
        'sway_focus': ('roles/desktop/templates/sway.config.j2', 'template',
                       {'desktop_sway_focus_follows_mouse': 'focus_follows_mouse '}, [('always', 'always')], None),
    }
    BAD = ['maybe', 'True ', 'yes no']  # words none of these options take
    REFUSED = {'journald': ['8k']}  # systemd ignores a lowercase size suffix

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        out = cls.out = Path(cls.tmp.name)
        cases = yaml.safe_load(cls.CASES)['cases']
        (out / 'cases.yml').write_text(cls.CASES)
        tasks = []
        for option, (src, kind, variables, extra, check) in cls.OPTIONS.items():
            items = '{{ cases + %s }}' % ([{'id': f'q_{w}', 'value': w, 'want': want} for w, want in extra])
            item_vars = {var: '{{ item.value }}' for var in variables}
            if kind == 'copy':
                task = dict(find_task(yaml.safe_load((ROOT / src).read_text()), 'Disable LLMNR and mDNS via resolved drop-in'))
                for key in ('notify', 'when'):
                    task.pop(key, None)
                task['ansible.builtin.copy'] = dict(task['ansible.builtin.copy'], dest=f'{out}/{option}-{{{{ item.id }}}}')
            else:
                task = {'ansible.builtin.template': {'src': str(ROOT / src), 'dest': f'{out}/{option}-{{{{ item.id }}}}',
                                                     'mode': '0600'}}
            # a failed render leaves its file out, which fails that option's test only
            tasks.append(dict(task, name=f'render {option}', vars=item_vars, loop=items, ignore_errors=True))
            if check:
                path, name = check
                found = find_task(yaml.safe_load((ROOT / path).read_text()), name)
                if found is None:  # no assert for this option: record that, the test fails on it
                    (out / f'{option}-asserts.json').write_text('null')
                    continue
                assert_task = {k: v for k, v in found.items() if k not in ('when', 'name')}
                assert_task['vars'] = dict(assert_task.get('vars') or {}, **item_vars)
                bad = '{{ cases + %s }}' % ([{'id': 'bad', 'value': w} for w in cls.BAD + cls.REFUSED.get(option, [])]
                                            + [{'id': 'extra', 'value': w} for w, _ in extra])
                tasks += [dict(assert_task, name=f'assert {option}', loop=bad, ignore_errors=True, register='_checked'),
                          {'name': f'record {option}', 'ansible.builtin.copy': {
                              'dest': f'{out}/{option}-asserts.json', 'mode': '0600',
                              'content': "{{ _checked.results | map(attribute='failed') | list | to_json }}"}}]
        play = [{'hosts': 'localhost', 'gather_facts': True, 'gather_subset': ['min'],
                 'vars_files': [str(ROOT / p) for p in VARS_FILES] + [str(out / 'cases.yml')],
                 'vars': BASE, 'tasks': tasks}]
        (out / 'play.yml').write_text(yaml.safe_dump(play))
        result = subprocess.run(
            [str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(out / 'play.yml')], cwd=ROOT,
            env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
            capture_output=True, text=True, timeout=max(180, TEST_TIMEOUT))
        if result.returncode:
            raise AssertionError(result.stdout[-3000:] + result.stderr)
        cls.cases = cases

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_options_are_written_as_yes_or_no(self):
        for option, (_, _, variables, extra, _) in self.OPTIONS.items():
            for case in self.cases + [{'id': f'q_{w}', 'want': want} for w, want in extra]:
                rendered = self.out / f'{option}-{case["id"]}'
                lines = rendered.read_text().splitlines() if rendered.exists() else ['(render failed)']
                for prefix in variables.values():
                    with self.subTest(option=option, case=case['id'], line=prefix):
                        self.assertIn(prefix + case['want'], lines)

    def test_asserts_take_booleans_and_refuse_other_words(self):
        for option, (_, _, _, extra, check) in self.OPTIONS.items():
            if not check:
                continue
            with self.subTest(option=option):
                failed = json.loads((self.out / f'{option}-asserts.json').read_text())
                self.assertIsNotNone(failed, f'no assert called {check[1]!r} in {check[0]}')
                self.assertEqual(failed, [False] * len(self.cases) + [True] * len(self.BAD + self.REFUSED.get(option, []))
                                 + [False] * len(extra))



class ResolvedStaleRetention(unittest.TestCase):
    """The resolved drop-in keeps expired DNS answers (StaleRetentionSec=), so a NetBird or tunnel hiccup, which fails
    every public lookup because NetBird's DNS is the only route for them, still resolves names asked for in the last
    hour. The value is validated in pre-flight, since it is written into a root-owned file."""

    VALUES = [('d_zero', 0, True), ('d_week_cap', 86400, True), ('d_hour', '3600', True),
              ('d_over', 86401, False), ('d_negative', -1, False), ('d_word', 'forever', False),
              ('d_inject', '10\nDNS=9.9.9.9', False), ('d_float', '1.5', False), ('d_bool', True, False)]

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        out = cls.out = Path(cls.tmp.name)
        render = dict(find_task(yaml.safe_load((ROOT / 'roles/system/tasks/dns_over_tls.yml').read_text()),
                                'Disable LLMNR and mDNS via resolved drop-in'))
        for key in ('notify', 'when'):
            render.pop(key, None)
        render['ansible.builtin.copy'] = dict(render['ansible.builtin.copy'], dest=f'{out}/dropin-{{{{ item.id }}}}')
        check = find_task(yaml.safe_load((ROOT / 'common/tasks/pre_flight_checks.yml').read_text()),
                          'Assert system_resolved_stale_retention_sec is a whole number of seconds')
        assert check, 'no pre-flight assert for system_resolved_stale_retention_sec'
        cases = [{'id': name, 'value': value} for name, value, _ in cls.VALUES]
        check = {k: v for k, v in check.items() if k not in ('when', 'name')}
        tasks = [dict(render, name='render', loop='{{ cases }}', ignore_errors=True,
                      vars={'system_resolved_stale_retention_sec': '{{ item.value }}'}),
                 dict(check, name='assert', loop='{{ cases }}', ignore_errors=True, register='_checked',
                      vars=dict(check['vars'], system_resolved_stale_retention_sec='{{ item.value }}')),
                 {'name': 'record', 'ansible.builtin.copy': {
                     'dest': f'{out}/asserts.json', 'mode': '0600',
                     'content': "{{ _checked.results | map(attribute='failed') | list | to_json }}"}}]
        play = [{'hosts': 'localhost', 'gather_facts': True, 'gather_subset': ['min'],
                 'vars_files': [str(ROOT / p) for p in VARS_FILES] + [str(ROOT / 'roles/system/defaults/main.yml')],
                 'vars': dict(BASE, cases=cases), 'tasks': tasks}]
        (out / 'play.yml').write_text(yaml.safe_dump(play))
        result = subprocess.run(
            [str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(out / 'play.yml')], cwd=ROOT,
            env=dict(os.environ, ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh')),
            capture_output=True, text=True, timeout=max(180, TEST_TIMEOUT))
        if result.returncode:
            raise AssertionError(result.stdout[-3000:] + result.stderr)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_default_is_one_hour_and_values_are_written_as_a_line(self):
        defaults = yaml.safe_load((ROOT / 'roles/system/defaults/main.yml').read_text())
        self.assertEqual(defaults['system_resolved_stale_retention_sec'], 3600)
        for name, value, ok in self.VALUES:
            if not ok:
                continue
            with self.subTest(case=name):
                lines = (self.out / f'dropin-{name}').read_text().splitlines()
                self.assertIn(f'StaleRetentionSec={int(value)}', lines)
                self.assertEqual(len([line for line in lines if line.startswith('StaleRetentionSec')]), 1)

    def test_pre_flight_takes_zero_to_a_day_and_refuses_the_rest(self):
        failed = json.loads((self.out / 'asserts.json').read_text())
        self.assertEqual(failed, [not ok for _, _, ok in self.VALUES])


class WindowManagerConfigsManaged(unittest.TestCase):
    """The i3, Sway and AeroSpace configs follow their settings on every run (hand edits kept as backups): a config
    seeded once (force: false) keeps the values of its first run, so a later desktop_wm_idle_lock_timeout never applies."""

    def test_linux_config_preserves_custom_settings_and_backs_up_changes_once(self):
        tasks = [production_task('roles/desktop/tasks/main.yml', name) for name in (
            'Deploy TERMINAL environment.d config (Sway/i3)', 'Deploy xdg-desktop-portal sway-portals.conf (Sway screen sharing)')]
        with tempfile.TemporaryDirectory() as home:
            variables = dict(ansible_facts={'user_dir': home}, is_linux=True, desktop_environment='sway',
                             system_is_container=False, desktop_terminal='foot', ansible_managed='Ansible managed')
            terminal = Path(home) / '.config/environment.d/terminal.conf'
            portal = Path(home) / '.config/xdg-desktop-portal/sway-portals.conf'
            originals = {terminal: 'OTHER=yes\nTERMINAL=myterm\n', portal: '[preferred]\ndefault=mine\n'}
            for path, contents in originals.items():
                path.parent.mkdir(parents=True)
                path.write_text(contents)
            run_tasks(tasks, variables, check=True)
            self.assertEqual({p: p.read_text() for p in originals}, originals)
            run_tasks(tasks, variables)
            self.assertFalse(any(r['changed'] for r in run_tasks(tasks, variables)))
            for path, contents in originals.items():
                with self.subTest(file=path.name):
                    self.assertEqual([p.read_text() for p in path.parent.glob(path.name + '.*~')], [contents])
                    self.assertIn(str(path.relative_to(home)), (ROOT / 'scripts/backup.sh').read_text())
            self.assertEqual(terminal.read_text(), 'OTHER=yes\nTERMINAL=foot\n')
            self.assertIn('ScreenCast=wlr', portal.read_text())

    def test_linux_config_skips_and_reports_symlinks(self):
        tasks = [production_task('roles/desktop/tasks/main.yml', name) for name in (
            'Deploy TERMINAL environment.d config (Sway/i3)', 'Deploy xdg-desktop-portal sway-portals.conf (Sway screen sharing)')]
        for dangling in (False, True):
            with tempfile.TemporaryDirectory() as home:
                variables = dict(ansible_facts={'user_dir': home}, is_linux=True, desktop_environment='sway',
                                 system_is_container=False, desktop_terminal='foot', ansible_managed='Ansible managed')
                links = [Path(home) / '.config' / rel for rel in ('environment.d/terminal.conf',
                                                                  'xdg-desktop-portal/sway-portals.conf')]
                for link in links:
                    link.parent.mkdir(parents=True)
                    target = Path(home) / link.name
                    if not dangling:
                        target.write_text('TERMINAL=kitty\n')
                    link.symlink_to(target)
                results = run_tasks(tasks, variables)
                for link in links:
                    with self.subTest(file=link.name, dangling=dangling):
                        self.assertTrue(link.is_symlink())
                        self.assertEqual(link.exists(), not dangling)
                        if not dangling:
                            self.assertEqual(link.read_text(), 'TERMINAL=kitty\n')
                        self.assertEqual(list(link.parent.iterdir()), [link])
                        self.assertTrue(any(str(link) in r.get('msg', '') and 'symlink' in r['msg'] for r in results))

    def test_disable_trackpoint_preserves_managed_edits_and_unmanaged_files(self):
        task = production_task('roles/desktop/tasks/main.yml', 'TrackPoint config for i3 (X11, xorg.conf.d)')
        task.pop('become')
        with tempfile.TemporaryDirectory() as home:
            task = json.loads(json.dumps(task).replace('/etc/X11/xorg.conf.d', home))
            templates = ROOT / 'roles/desktop/templates'
            production = next(t for t in task['block'] if 'ansible.builtin.template' in t)
            production['ansible.builtin.template']['src'] = str(templates / 'xorg-trackpoint.conf.j2')
            variables = dict(desktop_environment='i3', desktop_i3_trackpoint_id='IBM TrackPoint',
                             desktop_i3_trackpoint_accel_profile='flat', desktop_i3_trackpoint_pointer_accel='-0.5',
                             ansible_managed='Ansible managed — do not edit')
            path = Path(home) / '90-trackpoint.conf'
            run_tasks([task], variables)
            original = path.read_text()
            variables['desktop_i3_trackpoint_id'] = ''
            custom = original.split('\n', 1)[1]
            path.write_text(custom)
            run_tasks([task], variables)
            self.assertEqual(path.read_text(), custom)
            saved = []
            for contents, accel in ((original.replace('IBM TrackPoint', 'Custom Device'), '-0.5'), (original, '0'),
                                    ('# Ansible managed\n' + custom, '0')):
                with self.subTest(accel=accel):
                    variables['desktop_i3_trackpoint_pointer_accel'] = accel
                    path.write_text(contents)
                    run_tasks([task], variables, check=True)
                    self.assertEqual(path.read_text(), contents)
                    run_tasks([task], variables)
                    self.assertFalse(list(path.parent.glob('*.conf')))
                    saved.append(contents)
                    self.assertCountEqual([p.read_text() for p in path.parent.iterdir()], saved)

    def test_gnome_keyboard_options_can_be_cleared(self):
        defaults = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
        value = next(item['value'] for item in defaults['desktop_gnome_ui_dconf'] if item['key'].endswith('/xkb-options'))
        tasks = [{'ansible.builtin.debug': {'msg': value}, 'vars': {'desktop_gnome_xkb_options': options}}
                 for options in (['lv3:ralt_switch'], [])]
        before, after = run_tasks(tasks, {})
        self.assertIn('lv3:ralt_switch', before['msg'])
        self.assertEqual(after['msg'], '@as []')

    def test_disabled_linux_widgets_are_removed_after_switching_to_gnome(self):
        task = production_task('roles/desktop/tasks/main.yml', 'Deploy or remove the desktop widgets (sway)')
        task['ansible.builtin.include_tasks'] = str(ROOT / 'roles/desktop/tasks/linux_widgets.yml')
        with tempfile.TemporaryDirectory() as home:
            files = [Path(home) / f'{folder}/laptop-setup/widgets/{name}'
                     for folder, name in (('.local/share', 'config.json'), ('.cache', 'widgets.json'))]
            for path in files:
                path.parent.mkdir(parents=True)
                path.write_text('private location')
            variables = dict(ansible_facts={'user_dir': home, 'user_uid': os.getuid()}, is_linux=True, desktop_environment='gnome')
            run_tasks([task], dict(variables, desktop_linux_widgets=True))
            self.assertTrue(all(p.exists() for p in files))
            with in_flight_collector(home) as job:
                run_tasks([task], dict(variables, desktop_linux_widgets=False))
            self.assertEqual(job.returncode, 0, 'stop after config removal and before board removal')
            self.assertFalse(any(p.exists() for p in files))

    def test_window_manager_configs_are_rewritten_with_a_backup(self):
        def tasks(items):
            for item in items or []:
                yield item
                yield from tasks(item.get('block'))
        found = {}
        for task in tasks(yaml.safe_load((ROOT / 'roles/desktop/tasks/main.yml').read_text())):
            module = task.get('ansible.builtin.template') or {}
            if module.get('src') in ('i3.config.j2', 'sway.config.j2', 'aerospace.toml.j2'):
                found[module['src']] = module
        self.assertEqual(sorted(found), ['aerospace.toml.j2', 'i3.config.j2', 'sway.config.j2'])
        for src, module in found.items():
            with self.subTest(src=src):
                self.assertNotEqual(module.get('force'), False)
                self.assertIs(module.get('backup'), True)


class GoInstallTests(unittest.TestCase):
    def installs(self, version='1.26.0', server='sum.golang.org', status=200, tools=True):
        tasks = []
        for name in ('go_tools', 'subctl_versions'):
            tasks.extend(yaml.safe_load((ROOT / f'roles/packages/tasks/install_{name}.yml').read_text()))
        # Return a status for the configured checksum endpoint and block all other HTTP requests.
        for task in tasks:
            if 'ansible.builtin.uri' in task:
                url = task.pop('ansible.builtin.uri')['url']
                task.update({'ansible.builtin.debug': {'var': 'status'}, 'delay': 0,
                             'vars': {'endpoint': url, 'status': "{{ response if endpoint == expected else 403 }}"}})
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / '.cache').mkdir()
            log = home / 'installs'
            go = home / 'go-stub' / 'go'
            go.parent.mkdir()
            go.write_text(f'''#!/bin/sh
case "$1 $2" in
    "version ") echo "go version go{version} linux/amd64" ;;
    "env GOVERSION") echo go{version} ;;
    install*) for module do :; done; echo "$module $GOPROXY $GOSUMDB" >> "{log}" ;;
    *) exit 1 ;;
esac
''')
            go.chmod(0o755)
            variables = dict(ansible_facts={'user_dir': directory}, profile='work', _packages_linux_x86_work=True,
                             packages_go_install=[], packages_go_install_work=['example.org/tool@v1.0.0'] if tools else [],
                             packages_subctl_versioned=[dict(version='0.18.0', suffix='18')], packages_gotoolchain='auto',
                             packages_goproxy='https://proxy.example.org', packages_gosumdb=server,
                             expected=f'https://{server}/latest', response=status, network_proxied=False, csb_rhel=False)
            results = run_tasks([{'block': tasks, 'environment': {'PATH': f"{go.parent}:{os.environ['PATH']}"}}], variables)
            if status != 200:
                self.assertTrue(any('skipping Go tool installs' in str(r.get('msg')) for r in results))
            return log.read_text().splitlines() if log.exists() else []

    def test_auto_toolchain_with_public_proxy_blocked(self):
        self.assertIn('example.org/tool@v1.0.0 https://proxy.example.org sum.golang.org', self.installs(version='1.25.0'))

    def test_checksum_mirror_preserves_verifier_for_both_installers(self):
        env = 'https://proxy.example.org sum.golang.org https://sum.example.org:8443'
        self.assertEqual(self.installs(server='sum.example.org:8443'),
                         [f'example.org/tool@v1.0.0 {env}', f'github.com/submariner-io/subctl/cmd@v0.18.0 {env}'])


class SystemSafetyTests(unittest.TestCase):
    def test_ssh_validation_and_listener_precede_firewall_cutover(self):
        directory = ROOT / 'roles/system/tasks'
        core = yaml.safe_load((directory / 'hardening_core.yml').read_text())
        order = [t.get('ansible.builtin.import_tasks') or t.get('ansible.builtin.include_tasks') for t in core]
        self.assertEqual(core[order.index('firewall.yml')]['tags'], ['sys_remote_access'])
        self.assertLess(order.index('firewall.yml'), order.index('crypto_policy.yml'))
        firewall = yaml.safe_load((directory / 'firewall.yml').read_text())
        names = [t['name'] for t in firewall]
        deploy = next(i for i, t in enumerate(firewall) if t.get('ansible.builtin.import_tasks') == 'sshd.yml')
        self.assertLess(names.index('Check current default firewall zone'), deploy)
        self.assertLess(deploy, names.index('Open SSH port in firewall'))
        self.assertLess(names.index('Open SSH port in firewall'), names.index('Set default firewall zone to drop'))
        ssh = (directory / 'sshd.yml').read_text()
        self.assertNotIn('flush_handlers', ssh)
        self.assertNotIn('update-crypto-policies', ssh)

    def test_ssh_port_22_connection_guard_precedes_firewall_hardening(self):
        """Firewall hardening switches the default zone to drop and opens only ssh_port: the bare port-22 SSH guard
        must run before hardening_core.yml, not in sshd.yml after the firewall has already blocked port 22."""
        main_tasks = yaml.safe_load((ROOT / 'roles/system/tasks/main.yml').read_text())
        names = [t.get('name', '') for t in main_tasks]
        check_idx = names.index('Check if provisioning session is over SSH on port 22 (connection safety check)')
        fail_idx = names.index('Fail if changing SSH port while connected over port 22 outside tmux (prevents connection loss)')
        core_idx = next(i for i, t in enumerate(main_tasks)
                        if t.get('ansible.builtin.import_tasks') == 'hardening_core.yml')
        self.assertLess(check_idx, fail_idx)
        self.assertLess(fail_idx, core_idx)
        self.assertEqual(main_tasks[check_idx].get('tags'), ['sys_remote_access'])
        self.assertEqual(main_tasks[fail_idx].get('tags'), ['sys_remote_access'])
        sshd_names = [t.get('name', '') for t in yaml.safe_load((ROOT / 'roles/system/tasks/sshd.yml').read_text())]
        self.assertNotIn(names[fail_idx], sshd_names)

    def test_ssh_inputs_checked_before_firewall(self):
        tasks = yaml.safe_load((ROOT / 'roles/system/tasks/main.yml').read_text())
        core = next(i for i, t in enumerate(tasks) if t.get('ansible.builtin.import_tasks') == 'hardening_core.yml')
        guards = [t for t in tasks[:core] if 'system_ssh_extra_allow_users' in t['name'] or 'sshd inputs' in t['name']]
        valid = dict(csb_rhel=False, system_is_container=True, is_apt=False, real_user_id='operator', system_ssh_extra_allow_users=['friend'],
                     system_ssh_allow_agent_forwarding=False, system_ssh_allow_tcp_forwarding='local')
        for key, bad in [('system_ssh_extra_allow_users', ['bad name']), ('real_user_id', 'root'),
                         ('system_ssh_allow_tcp_forwarding', 'maybe'), ('system_ssh_allow_agent_forwarding', 'all')]:
            with self.subTest(key=key), self.assertRaisesRegex(AssertionError, key):
                run_tasks(guards, {**valid, key: bad})
        run_tasks(guards, valid)
        # Socket load-state validation can also abort the change. Substitute a failed unit probe.
        for guard in guards:
            for task in guard.get('block', []):
                if task.get('register') == '_system_sshd_socket_load':
                    task['ansible.builtin.command'] = {'argv': ['echo', 'error']}
        with self.assertRaisesRegex(AssertionError, 'Unexpected SSH socket'):
            run_tasks(guards, dict(valid, system_is_container=False))

    def test_tmp_dropin_respects_fstab(self):
        tasks = yaml.safe_load((ROOT / 'roles/system/tasks/mounts.yml').read_text())
        tasks = tasks[:next(i for i, t in enumerate(tasks) if t.get('register') == 'system_tmp_opts')]
        self.assertNotIn('--property=Type', json.dumps(tasks),
                         'tmpfs override must be decided from on-disk unit/fstab, not in-memory Type')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dest = root / 'tmp.mount.d/hardening.conf'
            fstab = root / 'fstab'
            native_file = root / 'tmp.mount'
            reloaded = root / 'reloaded'
            tasks = json.loads(json.dumps(tasks).replace('/etc/systemd/system', directory)
                               .replace('findmnt ', f'findmnt --tab-file {fstab} '))
            def iter_tasks(task_list):
                for task in task_list:
                    yield task
                    if 'block' in task:
                        yield from iter_tasks(task['block'])

            for task in iter_tasks(tasks):
                if 'ansible.builtin.systemd' in task:
                    task.pop('ansible.builtin.systemd')
                    task['ansible.builtin.shell'] = f'touch {reloaded}'

            def run_case(entry, unit_text, state_lines, native_exists=False, pre_hardening=None, reload_fails=False):
                reloaded.unlink(missing_ok=True)
                native_file.unlink(missing_ok=True)
                if native_exists:
                    native_file.write_text(unit_text)
                if pre_hardening is None:
                    dest.unlink(missing_ok=True)
                else:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(pre_hardening)
                fstab.write_text(entry + ' 0 0\n')
                case_tasks = json.loads(json.dumps(tasks))
                for task in iter_tasks(case_tasks):
                    if reload_fails and task.get('name') == 'Reload systemd before reading persistent tmp.mount settings':
                        task['ansible.builtin.shell'] = 'false'
                    if task.get('register') == '_tmp_unit_state':
                        task['ansible.builtin.command'] = {'argv': ['printf', '%s\n', *state_lines]}
                    if task.get('register') == '_tmp_unit_config':
                        if callable(unit_text):
                            task.pop('ansible.builtin.command')
                            task['ansible.builtin.shell'] = unit_text(reloaded)
                        elif unit_text is None:
                            task['ansible.builtin.command'] = {'argv': ['false']}
                        else:
                            task['ansible.builtin.command'] = {'argv': ['printf', '%s', unit_text]}
                results = run_tasks(case_tasks, dict(system_is_container=False, csb_rhel=False, system_tmp_noexec=True,
                                                     ansible_managed='Ansible managed — do not edit'))
                self.assertEqual(fstab.read_text(), entry + ' 0 0\n')
                return results, [r['msg'] for r in results if 'WARNING: /tmp' in r.get('msg', '')]

            vendor_tmpfs = '# /usr/lib/systemd/system/tmp.mount\n[Mount]\nType=tmpfs\nOptions=mode=1777\n'
            native_tmpfs = f'# {directory}/tmp.mount\n[Mount]\nType=tmpfs\nOptions=mode=1777\n'
            native_xfs = f'# {directory}/tmp.mount\n[Mount]\nType=xfs\nOptions=nosuid,nodev\n'
            native_ext4 = f'# {directory}/tmp.mount\n[Mount]\nType=ext4\nOptions=nosuid,nodev,noexec\n'
            gen_ext4 = '# /run/systemd/generator/tmp.mount\n[Mount]\nType=ext4\nOptions=defaults\n'
            gen_tmpfs = '# /run/systemd/generator/tmp.mount\n[Mount]\nType=tmpfs\nOptions=defaults\n'
            masked = '# Unit tmp.mount is masked.\n'

            for label, entry, unit, state, native_exists, expected, missing, source in [
                    # Native /etc unit with Type=tmpfs overrides disk-backed fstab: writes override, no warning
                    ('native tmpfs overrides fstab ext4', '/dev/test /tmp ext4 defaults', native_tmpfs,
                     ['NeedDaemonReload=no', f'FragmentPath={directory}/tmp.mount'], True, True, '', None),
                    # Generated disk unit from fstab: no override, warns naming /etc/fstab
                    ('fstab ext4 generated', '/dev/test /tmp ext4 defaults', gen_ext4,
                     ['NeedDaemonReload=no', 'FragmentPath=/run/systemd/generator/tmp.mount'], False, False,
                     'nosuid,nodev,noexec', '/etc/fstab'),
                    # Unreloaded vendor tmpfs unit with disk-backed fstab: fstab wins (even if reload couldn't run)
                    ('fstab ext4 beats vendor tmpfs', '/dev/test /tmp ext4 defaults', vendor_tmpfs,
                     ['NeedDaemonReload=no', 'FragmentPath=/usr/lib/systemd/system/tmp.mount'], False, False,
                     'nosuid,nodev,noexec', '/etc/fstab'),
                    # No unit on disk, fstab disk-backed with all options: no override, no warning
                    ('fstab ext4 hardened no unit', '/dev/test /tmp ext4 nosuid,nodev,noexec', None,
                     ['NeedDaemonReload=no', 'FragmentPath='], False, False, '', None),
                    # Native disk unit overrides tmpfs fstab: no override, warns naming tmp.mount
                    ('native xfs overrides fstab tmpfs', 'tmpfs /tmp tmpfs defaults', native_xfs,
                     ['NeedDaemonReload=no', f'FragmentPath={directory}/tmp.mount'], True, False, 'noexec', 'tmp.mount'),
                    # Generated tmpfs from fstab: writes override
                    ('fstab tmpfs generated', 'tmpfs /tmp tmpfs defaults', gen_tmpfs,
                     ['NeedDaemonReload=no', 'FragmentPath=/run/systemd/generator/tmp.mount'], False, True, '', None),
                    # Native disk unit overrides hardened fstab: warns about unit's missing noexec
                    ('native xfs overrides hardened fstab', '/dev/test /tmp xfs nosuid,nodev,noexec,quota', native_xfs,
                     ['NeedDaemonReload=no', f'FragmentPath={directory}/tmp.mount'], True, False, 'noexec', 'tmp.mount'),
                    # Native fully hardened disk unit: no override, no warning
                    ('native ext4 hardened', '/dev/test /tmp xfs defaults', native_ext4,
                     ['NeedDaemonReload=no', f'FragmentPath={directory}/tmp.mount'], True, False, '', None),
                    # Vendor tmpfs with no fstab entry: writes override
                    ('vendor tmpfs no fstab', '/dev/test / ext4 defaults', vendor_tmpfs,
                     ['NeedDaemonReload=no', 'FragmentPath=/usr/lib/systemd/system/tmp.mount'], False, True, '', None),
                    # Native disk unit with no fstab entry: warns
                    ('native xfs no fstab', '/dev/test / ext4 defaults', native_xfs,
                     ['NeedDaemonReload=no', f'FragmentPath={directory}/tmp.mount'], True, False, 'noexec', 'tmp.mount'),
                    # Masked tmp.mount: no override, no warning
                    ('masked unit', '/dev/test / ext4 defaults', masked,
                     ['NeedDaemonReload=no', f'FragmentPath={directory}/tmp.mount'], True, False, '', None),
                    # No unit and no fstab entry (RHEL default): no override, no warning
                    ('no unit no fstab', '/dev/test / ext4 defaults', None,
                     ['NeedDaemonReload=no', 'FragmentPath='], False, False, '', None)]:
                with self.subTest(label=label):
                    _, warnings = run_case(entry, unit, state, native_exists=native_exists)
                    self.assertEqual(bool(warnings), bool(missing), warnings)
                    if missing:
                        self.assertIn(missing, warnings[0])
                        self.assertIn(source, warnings[0])
                    self.assertEqual(dest.exists(), expected)
                    if expected:
                        self.assertIn('Options=mode=1777', dest.read_text())

            # Stale systemd state (NeedDaemonReload=yes): daemon-reload must run BEFORE reading tmp.mount
            with self.subTest(label='reloads before reading stale unit'):
                def cat_after_reload(flag):
                    return (f'if [ -f "{flag}" ]; then printf "%s" "{gen_ext4}"; '
                            f'else printf "%s" "{vendor_tmpfs}"; fi')
                _, warnings = run_case('/dev/test /tmp ext4 defaults', cat_after_reload,
                                       ['NeedDaemonReload=yes', 'FragmentPath=/usr/lib/systemd/system/tmp.mount'])
                self.assertTrue(reloaded.exists())
                self.assertFalse(dest.exists())
                self.assertEqual(len(warnings), 1)
                self.assertIn('nosuid,nodev,noexec', warnings[0])

            # Removing a stale unmodified role drop-in on a disk-backed /tmp must still warn (not credit deleted drop-in)
            with self.subTest(label='removes stale role drop-in and still warns'):
                run_case('/dev/test / ext4 defaults', vendor_tmpfs,
                         ['NeedDaemonReload=no', 'FragmentPath=/usr/lib/systemd/system/tmp.mount'])
                shipped = dest.read_text()
                combined = gen_ext4 + f'\n# {dest}\n' + shipped
                _, warnings = run_case('/dev/test /tmp ext4 defaults', combined,
                                       ['NeedDaemonReload=no', 'FragmentPath=/run/systemd/generator/tmp.mount'],
                                       pre_hardening=shipped)
                self.assertFalse(dest.exists())
                self.assertEqual(len(warnings), 1)
                self.assertIn('nosuid,nodev,noexec', warnings[0])

            # Hand-edited drop-in on a disk-backed /tmp is kept and its options are honored
            with self.subTest(label='preserves edited drop-in'):
                edited = '[Mount]\nOptions=nosuid,nodev,noexec\n'
                combined = gen_ext4 + f'\n# {dest}\n' + edited
                _, warnings = run_case('/dev/test /tmp ext4 defaults', combined,
                                       ['NeedDaemonReload=no', 'FragmentPath=/run/systemd/generator/tmp.mount'],
                                       pre_hardening=edited)
                self.assertEqual(dest.read_text(), edited)
                self.assertEqual(warnings, [])

            # If a needed daemon-reload fails, suppress new drop-in writes, warn, and still remove
            # the role's unmodified tmpfs drop-in when on-disk config shows /tmp is disk-backed.
            with self.subTest(label='reload failure does not write drop-in'):
                _, warnings = run_case('/dev/test / ext4 defaults', vendor_tmpfs,
                                       ['NeedDaemonReload=yes', 'FragmentPath=/usr/lib/systemd/system/tmp.mount'],
                                       reload_fails=True)
                self.assertFalse(dest.exists())
                self.assertEqual(len(warnings), 1)
                self.assertIn('daemon-reload', warnings[0])

            with self.subTest(label='reload failure removes role drop-in for disk-backed fstab'):
                _, warnings = run_case('/dev/test /tmp ext4 defaults', vendor_tmpfs,
                                       ['NeedDaemonReload=yes', 'FragmentPath=/usr/lib/systemd/system/tmp.mount'],
                                       pre_hardening=shipped, reload_fails=True)
                self.assertFalse(dest.exists())
                self.assertEqual(len(warnings), 1)
                self.assertIn('daemon-reload', warnings[0])

            with self.subTest(label='reload failure removes role drop-in for disk-backed native unit'):
                _, warnings = run_case('tmpfs /tmp tmpfs defaults', native_xfs,
                                       ['NeedDaemonReload=yes', 'FragmentPath=/usr/lib/systemd/system/tmp.mount'],
                                       native_exists=True, pre_hardening=shipped, reload_fails=True)
                self.assertFalse(dest.exists())
                self.assertEqual(len(warnings), 1)
                self.assertIn('daemon-reload', warnings[0])

            with self.subTest(label='reload failure preserves edited drop-in for disk-backed fstab'):
                edited = '[Mount]\nOptions=nosuid,nodev,noexec\n'
                _, warnings = run_case('/dev/test /tmp ext4 defaults', vendor_tmpfs,
                                       ['NeedDaemonReload=yes', 'FragmentPath=/usr/lib/systemd/system/tmp.mount'],
                                       pre_hardening=edited, reload_fails=True)
                self.assertTrue(dest.exists())
                self.assertEqual(dest.read_text(), edited)
                self.assertEqual(len(warnings), 1)
                self.assertIn('daemon-reload', warnings[0])

            with self.subTest(label='reload failure keeps role drop-in when native unit is tmpfs'):
                _, warnings = run_case('/dev/test /tmp ext4 defaults', native_tmpfs,
                                       ['NeedDaemonReload=yes', 'FragmentPath=/usr/lib/systemd/system/tmp.mount'],
                                       native_exists=True, pre_hardening=shipped, reload_fails=True)
                self.assertTrue(dest.exists())
                self.assertEqual(dest.read_text(), shipped)
                self.assertEqual(len(warnings), 1)
                self.assertIn('daemon-reload', warnings[0])

            with self.subTest(label='reload failure keeps role drop-in when no on-disk disk config'):
                _, warnings = run_case('/dev/test / ext4 defaults', vendor_tmpfs,
                                       ['NeedDaemonReload=yes', 'FragmentPath=/usr/lib/systemd/system/tmp.mount'],
                                       pre_hardening=shipped, reload_fails=True)
                self.assertTrue(dest.exists())
                self.assertEqual(dest.read_text(), shipped)
                self.assertEqual(len(warnings), 1)
                self.assertIn('daemon-reload', warnings[0])

    def test_stale_marker_cannot_rebuild_a_disabled_aide_database(self):
        plays = yaml.safe_load((ROOT / 'site.yml').read_text())
        probe = next(t for play in plays for t in play.get('post_tasks', []) if t.get('register') == '_aide_rebaseline_marker')
        probe.pop('become')
        probe.pop('ansible.builtin.stat')
        probe['ansible.builtin.debug'] = {'msg': 'would check marker'}
        self.assertTrue(run_tasks([probe], {'ansible_facts': {'system': 'Linux'}})[0].get('skipped'))

    def test_disabled_aide_only_removes_shipped_dnf_hooks(self):
        block = yaml.safe_load((ROOT / 'roles/system/tasks/aide_cleanup.yml').read_text())[0]
        # Include warnings from the following setup file. A disabled role can still have a running timer.
        setup = yaml.safe_load((ROOT / 'roles/system/tasks/aide.yml').read_text())
        warnings = [t for t in setup if 'ansible.builtin.debug' in t and 'not system_aide_enabled' in str(t.get('when'))]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            units = root / 'etc/systemd/system'
            units.mkdir(parents=True)
            owned = units / 'aide-check.service'
            shutil.copyfile(ROOT / 'roles/system/files' / owned.name, owned)
            # Rendered by c72cb6d17. A one-byte change must prevent deletion.
            legacy = """# Ansible managed — do not edit
# Run aide --update after dnf-automatic applies security updates.
# Without this, every update causes AIDE false-positive alerts that
# train operators to ignore them, defeating the purpose of AIDE.
# The '-' prefix makes this advisory — AIDE failures won't block updates.
[Service]
ExecStartPost=-/usr/bin/bash -c 'aide --update; [ -f /var/lib/aide/aide.db.new.gz ] && mv /var/lib/aide/aide.db.new.gz /var/lib/aide/aide.db.gz'
"""
            hook = units / 'dnf-automatic.service.d/aide-update.conf'
            edited = units / 'dnf5-automatic.service.d/aide-update.conf'
            for path in (hook, edited):
                path.parent.mkdir()
            edited.write_text(legacy.rstrip())
            keep = [root / 'var/lib/aide/aide.db.gz', root / 'var/lib/aide/aide.db.new.gz',
                    root / 'etc/aide.conf', root / 'etc/aide.conf.rpmsave']
            for path in keep:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('site data')
            block = json.loads(json.dumps(block).replace('/etc/', directory + '/etc/').replace('/var/lib/', directory + '/var/lib/'))
            for task in block['block']:
                self.assertNotIn('ansible.builtin.dnf', task)
                if 'ansible.builtin.import_tasks' in task:
                    task['ansible.builtin.import_tasks'] = str(ROOT / 'roles/system/tasks' / task['ansible.builtin.import_tasks'])
                if 'ansible.builtin.systemd' in task:
                    self.assertEqual(task.pop('ansible.builtin.systemd'), {'daemon_reload': True})
                    task['ansible.builtin.debug'] = {'msg': 'reload'}
            variables = dict(is_dnf=True, system_aide_enabled=False, csb_rhel=False, system_is_container=False,
                             role_path=str(ROOT / 'roles/system'), ansible_managed='Ansible managed — do not edit',
                             system_aide_check_calendar='daily', system_aide_check_random_delay='15m')
            timer = units / 'aide-check.timer'
            template = ROOT / 'roles/system/templates/aide-check.timer.j2'
            run_tasks([{'ansible.builtin.template': {'src': str(template), 'dest': str(timer)}}], variables)
            notify = units / 'aide-notify@.service'
            for unit in (notify, units / 'aide-rebaseline.service'):
                shutil.copyfile(ROOT / 'roles/system/files' / unit.name, unit)
            installed = [timer, owned, notify, units / 'aide-rebaseline.service']
            before = {p: p.read_bytes() for p in [*keep, *installed, edited]}
            for version in (legacy, (ROOT / 'roles/system/files/aide-update.conf').read_text()):
                hook.write_text(version)
                results = run_tasks([block, *warnings], variables)
                self.assertFalse(hook.exists())
                self.assertEqual({p: p.read_bytes() for p in before}, before)
                notices = [r['msg'] for r in results if 'AIDE' in r.get('msg', '') or 'system_aide_enabled' in r.get('msg', '')]
                self.assertEqual(len(notices), 1)
                self.assertIn('disable --now aide-check.timer', notices[0])
            for unit in installed:
                unit.unlink()
            results = run_tasks([block], variables)
            self.assertFalse(any('disable --now' in r.get('msg', '') for r in results))

    def test_download_only_preserves_edited_aide_hook(self):
        task = production_task('roles/system/tasks/dnf_automatic.yml', 'Remove AIDE update hook when dnf-automatic is download-only')
        task.pop('notify', None)
        task['ansible.builtin.import_tasks'] = str(ROOT / 'roles/system/tasks' / task['ansible.builtin.import_tasks'])
        with tempfile.TemporaryDirectory() as directory:
            service = 'dnf5-automatic.service'
            hook = Path(directory) / (service + '.d') / 'aide-update.conf'
            hook.parent.mkdir()
            task = json.loads(json.dumps(task).replace('/etc/systemd/system', directory))
            variables = dict(is_dnf=True, system_is_container=False, system_aide_enabled=True,
                             system_dnf_automatic_apply_updates=False, _dnf_auto_svc=service,
                             role_path=str(ROOT / 'roles/system'))
            shipped = (ROOT / 'roles/system/files/aide-update.conf').read_bytes()
            hook.write_bytes(shipped + b'# local\n')
            run_tasks([task], variables)
            self.assertTrue(hook.exists())
            self.assertEqual(hook.read_bytes(), shipped + b'# local\n')
            hook.write_bytes(shipped)
            run_tasks([task], variables)
            self.assertFalse(hook.exists())

    def test_usbguard_rejects_empty_candidate_before_replacing_rules(self):
        block = production_task('roles/system/tasks/usbguard.yml', 'Install and enable USBGuard')['block']
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory) / 'rules.conf'
            good = 'allow id 1050:0407'
            dest.write_text(good)
            tasks = block[next(i for i, t in enumerate(block) if t['name'].startswith('Warn about USBGuard')):
                          next(i for i, t in enumerate(block) if t['name'].startswith('Enforce usbguard'))]
            tasks = json.loads(json.dumps(tasks).replace('/etc/usbguard/rules.conf', str(dest))
                               .replace('usbguard-rules.conf.j2', str(ROOT / 'roles/system/templates/usbguard-rules.conf.j2')))
            for task in tasks:
                if 'ansible.builtin.template' in task:
                    task.pop('notify')
                    for field in ('owner', 'group'):
                        task['ansible.builtin.template'].pop(field)
            variables = dict(_system_usbguard_pending=False, system_usbguard_whitelist=[], system_usbguard_extra_rules=[])
            with self.assertRaisesRegex(AssertionError, 'no allow rules'):
                run_tasks(tasks, variables)
            self.assertEqual(dest.read_text(), good)
            run_tasks(tasks, dict(variables, system_usbguard_extra_rules=[good]))
            self.assertIn(good, dest.read_text().splitlines())

    def test_sshd_opens_ports_before_changing_config_on_disk(self):
        block = production_task('roles/system/tasks/sshd.yml', 'Deploy and validate sshd hardening config')['block']
        openings = [i for i, task in enumerate(block) if task.get('ansible.posix.firewalld', {}).get('state') == 'enabled']
        self.assertTrue(openings)
        registers = [task.get('register') for task in block]
        changes = [registers.index(name) for name in ('_sshd_template', '_sshd_include', '_sshd_moved')]
        self.assertLess(max(openings), changes[0])
        self.assertEqual(changes, sorted(changes))

    def test_sshd_cutover_and_rollback(self):
        deploy = production_task('roles/system/tasks/sshd.yml', 'Deploy and validate sshd hardening config')
        cleanup = production_task('roles/system/tasks/sshd.yml', 'Discard staged SSH drop-ins after successful validation')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dest = root / 'sshd_config.d/00-hardening.conf'
            dest.parent.mkdir()
            main = root / 'sshd_config'
            main.write_text('# site config\n')
            candidate = root / 'candidate'
            candidate.write_text('Port 722\n')
            extras = [dest.parent / '10-local.conf', dest.parent / '20-local.conf']
            kept = dest.parent / '50-redhat.conf'
            kept.write_text('package')
            for path in extras:
                path.write_text(path.name)
                path.chmod(0o640)
            log = root / 'log'
            bindir = root / 'bin'
            bindir.mkdir()
            fw_stub = bindir / 'firewall-cmd'
            fw_stub.write_text('#!/usr/bin/python3\nimport sys\n'
                               'zone = next(a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--zone="))\n'
                               'print("2022/tcp" if zone == "work" else "722/tcp")\n')
            fw_stub.chmod(0o755)
            # Substitute only the privileged operations. Observe actual files on each reload.
            deploy = json.loads(json.dumps(deploy).replace('/etc/ssh/', directory + '/')
                                .replace('sshd-hardening.conf.j2', str(candidate)))
            deploy.pop('when')
            for task in deploy['block'] + deploy['rescue']:
                task.pop('notify', None)
                for module in ('ansible.builtin.template', 'ansible.builtin.copy'):
                    for field in ('owner', 'group'):
                        task.get(module, {}).pop(field, None)
                if task.get('register') == '_sshd_unmanaged':
                    task['environment'] = {'PATH': f"{bindir}:{os.environ['PATH']}"}
                if 'ansible.builtin.systemd' in task:
                    self.assertEqual(task.pop('ansible.builtin.systemd')['state'], 'reloaded')
                    task['ansible.builtin.shell'] = (
                        f'if grep -q Include {main}; then echo reload >> {log}; test "{{{{ fault }}}}" != reload; '
                        f'else test -f {extras[0]} && grep -q "Port 2022" {dest} && echo restore >> {log}; fi')
                if task.get('register') == '_sshd_local_label':
                    task['ansible.builtin.command'] = {'argv': ['echo', '{{ previous_label | to_json }}']}
                if 'community.general.seport' in task:
                    task.pop('community.general.seport')
                    task['ansible.builtin.command'] = {'cmd': 'true'}
                if 'semanage' in str(task.get('ansible.builtin.command')):
                    args = task['ansible.builtin.command']
                    args['argv'] = args['argv'].replace("'semanage'", "'echo'")
                    task['register'] = '_restore_label'
                    task['failed_when'] = "('site_port_t' if previous_label else '-d') not in _restore_label.stdout"
                if 'ansible.posix.firewalld' in task:
                    args = task.pop('ansible.posix.firewalld')
                    self.assertEqual(args['port'], '{{ ssh_port }}/tcp')
                    self.assertNotIn('timeout', args)
                    task.setdefault('vars', {})['rule'] = args
                    task['ansible.builtin.shell'] = (
                        "echo {{ rule.state }} {{ rule.zone }} {{ 'permanent' if rule.permanent else 'runtime' }} "
                        f">> {log}")
                    task['failed_when'] = 'rule.permanent == rule.immediate'
                    if args['state'] == 'enabled':
                        task['failed_when'] += " or (fault == 'firewall' and rule.zone == 'live' and rule.immediate)"
                        task['changed_when'] = "rule.zone not in (['work', 'saved'] if rule.permanent else ['work', 'live'])"
                if task.get('ansible.builtin.command', {}).get('cmd') == 'sshd -t':
                    task.pop('ansible.builtin.command')
                    task['ansible.builtin.shell'] = f'echo validate >> {log}; test "{{{{ fault }}}}" != syntax'
                if 'ss -Htlpn' in str(task.get('ansible.builtin.shell')):
                    task['retries'] = 1
                    task['delay'] = 0
                    task['ansible.builtin.shell']['cmd'] = (
                        'systemctl() { :; }\nss() {\n'
                        f'  port=2022; if grep -q Include {main}; then port=722; fi\n'
                        f'  echo probe-$port >> {log}\n'
                        '  proc=sshd; if [ "$port" = 722 ] && [ "{{ fault }}" = bind ]; then proc=other; fi\n'
                        '  echo "LISTEN 0 128 [::]:$port *:* users:((\\"$proc\\",pid=1,fd=3))"\n}\n'
                        + task['ansible.builtin.shell']['cmd'])
            zones = dict(public=dict(interfaces=[], sources=[], services=['ssh'], ports=[]),
                         work=dict(interfaces=['eth0'], sources=[], services=[], ports=[['2022', 'tcp']]),
                         saved=dict(interfaces=['eth1'], sources=[], services=['ssh'], ports=[]),
                         live=dict(interfaces=['eth2'], sources=[], services=['ssh'], ports=[]))
            variables = dict(csb_detected=False, csb_rhel=False, is_apt=False, system_is_container=False, ssh_port=722,
                             ansible_facts={'selinux': {'status': 'enabled'}}, system_firewalld_running=True,
                             system_firewall_manage_zone=True, _system_physical_interfaces=[],
                             system_firewall_info=dict(firewalld_info=dict(default_zone='public', zones=zones)))
            for fault in ('syntax', 'unmanaged', 'firewall', 'reload', 'bind', ''):
                with self.subTest(fault=fault):
                    log.write_text('')
                    variables['previous_label'] = ['site_port_t', 's0'] if fault == 'bind' else None
                    if fault != 'syntax':
                        dest.write_text('Port 2022\n')
                    if not fault:
                        run_tasks([deploy, cleanup], dict(variables, fault=fault))
                        self.assertEqual(dest.read_text(), candidate.read_text())
                        self.assertFalse(any(p.exists() for p in extras))
                        self.assertIn('Include', main.read_text())
                    else:
                        message = 'work.*722/tcp' if fault == 'unmanaged' else 'SSH configuration rolled back'
                        with self.assertRaisesRegex(AssertionError, message):
                            run_tasks([deploy, cleanup], dict(variables, fault=fault, system_firewall_manage_zone=fault != 'unmanaged'))
                        self.assertEqual(main.read_text(), '# site config\n')
                        self.assertEqual(dest.read_text() if dest.exists() else None, None if fault == 'syntax' else 'Port 2022\n')
                        for path in extras:
                            self.assertEqual(path.read_text(), path.name)
                            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
                    self.assertFalse(list(dest.parent.glob('.pending-*')))
                    self.assertEqual(kept.read_text(), 'package')
                    events = log.read_text().splitlines()
                    if fault == 'unmanaged':
                        self.assertNotIn('reload', events)
                        continue
                    self.assertCountEqual([e for e in events if e.startswith('disabled ')],
                                          ['disabled public permanent', 'disabled public runtime',
                                           'disabled saved runtime', 'disabled live permanent'] if fault else [])
                    before_reload = events[:events.index('reload')] if 'reload' in events else events
                    self.assertCountEqual([e for e in before_reload if e.startswith('enabled ')],
                                          [f'enabled {z} {scope}' for z in zones for scope in ('permanent', 'runtime')])
                    if fault == 'firewall':
                        self.assertNotIn('validate', events)
                    if fault in ('syntax', 'firewall'):
                        self.assertNotIn('reload', events)
                        continue
                    self.assertLess(events.index('validate'), events.index('reload'))
                    if fault != 'reload':
                        self.assertIn('probe-722', events)
                    if fault:
                        self.assertIn('probe-2022', events[events.index('restore') + 1:])

    def test_sshd_unmanaged_zone_guards(self):
        deploy = production_task('roles/system/tasks/sshd.yml', 'Deploy and validate sshd hardening config')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dest = root / 'sshd_config.d/00-hardening.conf'
            dest.parent.mkdir()
            main = root / 'sshd_config'
            main.write_text('# site config\n')
            candidate = root / 'candidate'
            candidate.write_text('Port 722\n')
            log = root / 'log'
            bindir = root / 'bin'
            bindir.mkdir()
            fw_stub = bindir / 'firewall-cmd'
            fw_stub.write_text('#!/usr/bin/python3\nimport os\n'
                               'print("" if os.environ.get("PORT_MISSING") == "1" else "722/tcp")\n')
            fw_stub.chmod(0o755)
            deploy = json.loads(json.dumps(deploy).replace('/etc/ssh/', directory + '/')
                                .replace('sshd-hardening.conf.j2', str(candidate)))
            deploy.pop('when')
            for task in deploy['block'] + deploy['rescue']:
                task.pop('notify', None)
                for module in ('ansible.builtin.template', 'ansible.builtin.copy'):
                    for field in ('owner', 'group'):
                        task.get(module, {}).pop(field, None)
                if task.get('register') == '_sshd_unmanaged':
                    task['environment'] = {
                        'PATH': f"{bindir}:{os.environ['PATH']}",
                        'PORT_MISSING': "{{ '1' if (port_missing | bool) else '0' }}",
                    }
                if 'ansible.builtin.systemd' in task:
                    task.pop('ansible.builtin.systemd')
                    task['ansible.builtin.shell'] = f'echo reload >> {log}'
                if task.get('register') == '_sshd_local_label':
                    task['ansible.builtin.command'] = {'argv': ['echo', 'null']}
                if 'community.general.seport' in task:
                    task.pop('community.general.seport')
                    task['ansible.builtin.command'] = {'cmd': 'true'}
                if 'ansible.posix.firewalld' in task:
                    args = task.pop('ansible.posix.firewalld')
                    task['ansible.builtin.shell'] = f"echo {args['state']} {args['zone']} >> {log}"
                if task.get('ansible.builtin.command', {}).get('cmd') == 'sshd -t':
                    task.pop('ansible.builtin.command')
                    task['ansible.builtin.shell'] = f'echo validate >> {log}'
                if 'ss -Htlpn' in str(task.get('ansible.builtin.shell')):
                    task['retries'] = 1
                    task['delay'] = 0
                    task['ansible.builtin.shell']['cmd'] = (
                        'systemctl() { :; }\nss() {\n'
                        f'  port=2022; if grep -q Include {main}; then port=722; fi\n'
                        '  echo "LISTEN 0 128 [::]:$port *:* users:((\\"sshd\\",pid=1,fd=3))"\n}\n'
                        + task['ansible.builtin.shell']['cmd'])

            base = dict(csb_detected=False, csb_rhel=False, is_apt=False, system_is_container=False, ssh_port=722,
                        ansible_facts={'selinux': {'status': 'disabled'}}, system_firewalld_running=True,
                        _system_physical_interfaces=['eth0'], port_missing=True)

            # Item 1: unmanaged-zone check excludes libvirt just like the permit task does.
            with self.subTest('unmanaged excludes libvirt'):
                main.write_text('# site config\n')
                dest.write_text('Port 2022\n')
                log.write_text('')
                zones = dict(public=dict(interfaces=[], sources=[], services=['ssh'], ports=[]),
                             trusted=dict(interfaces=['tailscale0'], sources=[], services=['ssh'], ports=[]),
                             libvirt=dict(interfaces=['virbr0'], sources=[], services=['ssh'], ports=[]))
                run_tasks([deploy], dict(base, system_firewall_manage_zone=False,
                                         system_firewall_info=dict(firewalld_info=dict(default_zone='public', zones=zones))))
                events = log.read_text().splitlines()
                self.assertIn('reload', events)
                self.assertNotIn('enabled libvirt', events)

            # Managed zone with SSH port change refuses ANY zone other than drop, trusted and libvirt
            # that has sources, regardless of services/ports or whether the new port is already open.
            for label, extra_zones, expected_names in [
                    ('source zone with ssh service',
                     dict(office=dict(interfaces=[], sources=['10.0.0.0/8'], services=['ssh'], ports=[])),
                     ['office']),
                    ('non-ssh source zone',
                     dict(printers=dict(interfaces=[], sources=['10.2.0.0/24'], services=['ipp'], ports=[])),
                     ['printers']),
                    ('source zone already permitting new port',
                     dict(office=dict(interfaces=[], sources=['10.0.0.0/8'], services=[], ports=[['722', 'tcp']])),
                     ['office'])]:
                with self.subTest(label):
                    main.write_text('# site config\n')
                    dest.write_text('Port 2022\n')
                    log.write_text('')
                    zones = dict(public=dict(interfaces=[], sources=[], services=['ssh'], ports=[]), **extra_zones)
                    with self.assertRaises(AssertionError) as ctx:
                        run_tasks([deploy], dict(base, system_firewall_manage_zone=True,
                                                 port_missing=label != 'source zone already permitting new port',
                                                 system_firewall_info=dict(firewalld_info=dict(default_zone='public', zones=zones))))
                    msg = str(ctx.exception)
                    for name in expected_names:
                        self.assertIn(name, msg)
                    self.assertIn('system_firewall_manage_zone: false', msg)
                    self.assertEqual(main.read_text(), '# site config\n')
                    self.assertEqual(dest.read_text(), 'Port 2022\n')
                    self.assertEqual(log.read_text(), '')

            # Excluded zones (drop, trusted, libvirt) with sources and interface-only zones proceed,
            # and a source-bound drop zone gets the new-port opening before reload even
            # when its previous access came from a port range rather than an exact port entry.
            with self.subTest('drop, trusted and libvirt source zones allowed'):
                main.write_text('# site config\n')
                dest.write_text('Port 2022\n')
                log.write_text('')
                zones = dict(public=dict(interfaces=['eth0'], sources=[], services=['ssh'], ports=[]),
                             drop=dict(interfaces=[], sources=['10.0.0.0/8'], services=[], ports=[['2000-2100', 'tcp']]),
                             trusted=dict(interfaces=[], sources=['10.1.0.0/16'], services=['ssh'], ports=[]),
                             libvirt=dict(interfaces=[], sources=['192.168.122.0/24'], services=['ssh'], ports=[]))
                run_tasks([deploy], dict(base, system_firewall_manage_zone=True, port_missing=True,
                                         system_firewall_info=dict(firewalld_info=dict(default_zone='public', zones=zones))))
                events = log.read_text().splitlines()
                self.assertIn('enabled drop', events)
                self.assertLess(events.index('enabled drop'), events.index('reload'))
                self.assertNotIn('enabled trusted', events)
                self.assertNotIn('enabled libvirt', events)

            # A drop zone without sources (not default, no physical interfaces) is not opened early,
            # and with zone management off a source-bound drop zone without SSH rules is untouched.
            with self.subTest('drop without sources or under unmanaged zone is not opened early'):
                for manage, sources in [(True, []), (False, ['10.0.0.0/8'])]:
                    main.write_text('# site config\n')
                    dest.write_text('Port 2022\n')
                    log.write_text('')
                    zones = dict(public=dict(interfaces=['eth0'], sources=[], services=['ssh'], ports=[]),
                                 drop=dict(interfaces=[], sources=sources, services=[], ports=[]))
                    run_tasks([deploy], dict(base, system_firewall_manage_zone=manage, port_missing=True,
                                             system_firewall_info=dict(firewalld_info=dict(default_zone='public', zones=zones))))
                    events = log.read_text().splitlines()
                    self.assertIn('reload', events)
                    self.assertNotIn('enabled drop', events)

            # Unchanged SSH port does not trigger the source-bound guard.
            with self.subTest('unchanged port skips source zone guard'):
                main.write_text('Include /etc/ssh/sshd_config.d/*.conf\n')
                dest.write_text('Port 722\n')
                log.write_text('')
                zones = dict(public=dict(interfaces=['eth0'], sources=[], services=['ssh'], ports=[]),
                             office=dict(interfaces=[], sources=['10.0.0.0/8'], services=['ipp'], ports=[]))
                run_tasks([deploy], dict(base, system_firewall_manage_zone=True, port_missing=True,
                                         system_firewall_info=dict(firewalld_info=dict(default_zone='public', zones=zones))))
                events = log.read_text().splitlines()
                self.assertIn('validate', events)
                self.assertNotIn('enabled office', events)

    def test_sshd_unmanaged_zone_port_ranges(self):
        check = production_task('roles/system/tasks/sshd.yml', 'Check the new SSH port in unmanaged access zones')
        refuse = production_task('roles/system/tasks/sshd.yml', 'Refuse a port change that would cut off unmanaged SSH access')
        self.assertNotIn('ansible.posix.firewalld', check,
                         'firewalld module permanent queryPort misses port ranges like 700-750/tcp')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bindir = root / 'bin'
            bindir.mkdir()
            state = root / 'fw-ports.json'
            stub = bindir / 'firewall-cmd'
            stub.write_text(
                '#!/usr/bin/python3\n'
                'import json, sys\n'
                f'data = json.loads(open({str(state)!r}).read())\n'
                'scope = "permanent" if "--permanent" in sys.argv else "runtime"\n'
                'zone = next(a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--zone="))\n'
                'assert "--list-ports" in sys.argv, sys.argv\n'
                'print(data[scope].get(zone, ""))\n')
            stub.chmod(0o755)
            check['environment'] = {'PATH': f"{bindir}:{os.environ['PATH']}"}
            base = dict(system_is_container=False, system_firewalld_running=True, system_firewall_manage_zone=False,
                        _sshd_port_change=True, _sshd_old={'stdout_lines': ['2022']}, ssh_port=722,
                        _system_physical_interfaces=['eth0'])
            src_zone = dict(interfaces=[], sources=['10.0.0.0/8'], services=['ssh'], ports=[])

            # Accepted: exact port or configured tcp range (including boundaries) in both runtime and permanent.
            accepted = {
                'range_both': ('700-750/tcp', '700-750/tcp'),
                'range_perm': ('722/tcp', '700-750/tcp'),
                'range_rt': ('700-750/tcp', '722/tcp'),
                'edge_lo': ('722-750/tcp', '722-750/tcp'),
                'edge_hi': ('700-722/tcp', '700-722/tcp'),
                'reversed_range': ('750-700/tcp', '750-700/tcp'),
                'exact': ('22/tcp 722/tcp', '722/tcp'),
            }
            state.write_text(json.dumps({
                'runtime': {z: rt for z, (rt, _) in accepted.items()},
                'permanent': {z: perm for z, (_, perm) in accepted.items()},
            }))
            zones = dict(public=dict(interfaces=[], sources=[], services=['ssh'], ports=[]),
                         **{z: src_zone for z in accepted})
            results = run_tasks([check, refuse],
                                dict(base, system_firewall_info=dict(firewalld_info=dict(default_zone='public', zones=zones))))
            checked = [r['item']['key'] for r in results[0]['results'] if 'rc' in r]
            self.assertEqual(set(checked), set(accepted))

            # Refused: missing in runtime, missing in permanent, wrong protocol, or outside range.
            refused = {
                'perm_only': ('22/tcp', '700-750/tcp'),
                'rt_only': ('700-750/tcp', '22/tcp'),
                'udp_range': ('700-750/udp', '700-750/udp'),
                'outside_range': ('700-721/tcp 723-750/tcp', '700-721/tcp 723-750/tcp'),
            }
            combined = {'range_both': accepted['range_both'], **refused}
            state.write_text(json.dumps({
                'runtime': {z: rt for z, (rt, _) in combined.items()},
                'permanent': {z: perm for z, (_, perm) in combined.items()},
            }))
            zones = dict(public=dict(interfaces=[], sources=[], services=['ssh'], ports=[]),
                         **{z: src_zone for z in combined})
            for name, spec, proto in [('old_range', '2000-2100', 'tcp'), ('outside', '2000-2021', 'tcp'),
                                      ('udp', '2000-2100', 'udp')]:
                zones[name] = dict(src_zone, services=[], ports=[[spec, proto]])
            with self.assertRaises(AssertionError) as ctx:
                run_tasks([check, refuse],
                          dict(base, system_firewall_info=dict(firewalld_info=dict(default_zone='public', zones=zones))))
            fail_msg = json.JSONDecoder().raw_decode(str(ctx.exception))[0]['plays'][0]['tasks'][-1]['hosts']['localhost']['msg']
            self.assertRegex(fail_msg, r'In old_range, outside_range, perm_only, rt_only, udp_range,\s+allow 722/tcp')
            self.assertNotIn('range_both', fail_msg)

    def test_fips_stops_before_firewall(self):
        tasks = yaml.safe_load((ROOT / 'roles/system/tasks/main.yml').read_text())
        core = next(i for i, t in enumerate(tasks) if t.get('ansible.builtin.import_tasks') == 'hardening_core.yml')
        guards = [t for t in tasks[:core] if 'FIPS' in t['name']]
        self.assertEqual(guards[0]['tags'], ['sys_remote_access'])
        with self.assertRaisesRegex(AssertionError, 'FIPS is incompatible'):
            run_tasks(guards, dict(csb_rhel=False, ansible_facts={'fips': True}))
        run_tasks(guards, dict(csb_rhel=False, ansible_facts={'fips': False}))

    def test_identity_comes_from_invoking_uid(self):
        tasks = yaml.safe_load((ROOT / 'pre-flight.yml').read_text())[0]['tasks']
        capture = next(t for t in tasks if t['name'] == 'Capture real user identity for early checks')
        account = pwd.getpwuid(os.getuid())
        facts = run_tasks([capture], {})[0]['ansible_facts']
        self.assertEqual((facts['real_user_id'], facts['real_user_home']), (account.pw_name, account.pw_dir))

    def test_root_cron_notice_does_not_print_jobs(self):
        block = yaml.safe_load((ROOT / 'roles/system/tasks/cron.yml').read_text())[0]['block']
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'root'
            path.write_text('TOKEN=fixture-canary\n')
            tasks = [t for t in block if 'root crontab' in t['name'] and 'non-root' not in t['name']]
            tasks = json.loads(json.dumps(tasks).replace('/var/spool/cron/root', str(path)))
            log = json.dumps(run_tasks(tasks, {}))
            self.assertNotIn('fixture-canary', log)
            self.assertIn(f'{path.stat().st_size} bytes', log)

    def test_hardening_write_failures_are_fatal(self):
        for filename, name in [('cron', 'Harden cron directory permissions (CIS 5.1.2-5.1.7)'),
                               ('firmware', 'Harden fwupd configuration (OnlyTrusted, UriSchemes)')]:
            with self.subTest(filename=filename):
                task = production_task(f'roles/system/tasks/{filename}.yml', name)
                task.pop('ansible.builtin.file' if filename == 'cron' else 'community.general.ini_file')
                task['ansible.builtin.command'] = {'cmd': '/usr/bin/false'}
                with self.assertRaisesRegex(AssertionError, 'non-zero return code'):
                    run_tasks([task], dict(csb_rhel=False, system_is_container=False, _system_cron_harden_stat={
                        'results': [{'item': {'path': 'fixture'}, 'stat': {'exists': True}}]}))

    def test_aging_does_not_expire_password_on_apply(self):
        source = yaml.safe_load((ROOT / 'roles/system/tasks/account_hardening.yml').read_text())
        tasks = source[next(i for i, t in enumerate(source) if t.get('register') == '_shadow_entry_result') + 1:
                       next(i for i, t in enumerate(source) if t['name'].startswith('Warn if password aging'))]
        def replace_chage(tasks):
            for task in tasks:
                if task.get('register') == '_chage_result':
                    task['ansible.builtin.command'] = {'cmd': '/usr/bin/true'}
                replace_chage(task.get('block', []))
        replace_chage(tasks)
        for age in (1, 366, 396):
            with self.subTest(age=age):
                entry = ['x', str(20000 - age), '0', '99999', '7', '']
                variables = dict(real_user_id='fixture', csb_rhel=False, system_is_container=False,
                                 ansible_facts={'date_time': {'epoch': 20000 * 86400}},
                                 system_pass_min_days=1, system_pass_max_days=365, system_pass_warn_age=7, system_inactive_days=30,
                                 _shadow_entry_result={'ansible_facts': {'getent_shadow': {'fixture': entry}}})
                if age > 365:
                    with self.assertRaisesRegex(AssertionError, 'renew'):
                        run_tasks(tasks, variables)
                else:
                    self.assertTrue(run_tasks(tasks, variables)[-1]['changed'])

    def test_failed_version_probe_reinstalls_even_with_matching_output(self):
        for kind in ('binary', 'tarball'):
            with self.subTest(kind=kind):
                download = yaml.safe_load((ROOT / f'roles/packages/tasks/install_{kind}.yml').read_text())[0]['block'][1]
                task = {'ansible.builtin.debug': {'msg': 'repair'}, 'when': download['when'],
                        'vars': {f'_install_{kind}_check': '{{ item }}', 'version_string': 'v2'},
                        'loop': [dict(rc=rc, stdout=out, stderr='') for rc, out in [(0, 'v2'), (124, 'v2'), (127, ''), (0, 'v1')]]}
                results = run_tasks([task], {})[0]['results']
                self.assertEqual(['skip_reason' in r for r in results], [True, False, False, False])

    def test_upstream_kubectl_replaces_vendor_build_with_same_version(self):
        import hashlib
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            binary = home / 'kubectl'
            binary.write_text('#!/bin/sh\necho v1.36.3+vendor.1\n')
            binary.chmod(0o755)
            upstream = home / 'upstream'
            upstream.write_bytes(b'pinned upstream build')
            tasks = yaml.safe_load((ROOT / 'roles/packages/tasks/install_kubectl_upstream.yml').read_text()
                                   .replace('/usr/local/bin', directory).replace('/var/lib/ansible-packages', str(home / 'state')))
            for task in tasks[0]['block']:
                task.pop('become', None)
                if 'ansible.builtin.get_url' in task:
                    task['ansible.builtin.get_url']['url'] = upstream.as_uri()
                    task['delay'] = 0
            variables = dict(packages_kubectl_version='1.36.3', csb_rhel=False,
                             packages_kubectl_sha256=hashlib.sha256(upstream.read_bytes()).hexdigest())
            run_tasks(tasks, variables)
            self.assertEqual((home / 'state/kubectl-source').read_text(), 'upstream')
            self.assertEqual(binary.read_bytes(), upstream.read_bytes())
            upstream.unlink()  # a matching digest needs no download
            self.assertFalse(any(r.get('changed') or r.get('failed') for r in run_tasks(tasks, variables)))

    def test_unverified_krew_never_runs(self):
        install = yaml.safe_load((ROOT / 'roles/packages/tasks/install_krew.yml').read_text())[0]
        repair = next(t for t in install['block'] if t['name'].startswith('Install or repair'))
        verify = next(t for t in repair['block'] if t['name'].startswith('Verify the extracted'))
        main = yaml.safe_load((ROOT / 'roles/packages/tasks/main.yml').read_text())
        stat_task = next(t for t in main if t.get('register') == '_krew_binary_stat')
        plugins = next(t for t in main if t.get('name', '').startswith('Krew post-install'))
        update = dict(next(t for t in plugins['block'] if t['name'].startswith('Update krew')), when=plugins['when'])
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            launcher = home / '.krew/bin/kubectl-krew'
            launcher.parent.mkdir(parents=True)
            marker = home / 'executed'
            binary = home / 'krew-linux_amd64'
            binary.write_text(f'#!/bin/sh\ntouch "{marker}"\n')
            binary.chmod(0o755)
            launcher.symlink_to(binary)
            variables = dict(ansible_facts={'user_dir': directory}, _packages_linux_x86_work=True, csb_rhel=False,
                             packages_krew_binary_sha256='0' * 64, _krew_bootstrap_tmpdir={'path': directory})
            with self.subTest('failed repair'):
                run_tasks([stat_task, update], variables)
                self.assertFalse(marker.exists())
            with self.subTest('matching launcher'):
                import hashlib
                digest = hashlib.sha256(binary.read_bytes()).hexdigest()
                run_tasks([stat_task, update], dict(variables, packages_krew_binary_sha256=digest))
                self.assertTrue(marker.exists())
            with self.subTest('checksum failure'):
                install['block'] = [verify]
                with self.assertRaisesRegex(AssertionError, 'SECURITY: SHA256'):
                    run_tasks([install], variables)

    def test_unpinned_keyscan_host_skips_rescan_when_already_in_known_hosts(self):
        """Genuine TOFU: unpinned hosts must check known_hosts before ssh-keyscan so a changed key is not silently overwritten."""
        tasks = yaml.safe_load((ROOT / 'roles/ssh/tasks/keyscan_host.yml').read_text())
        block = next(t['block'] for t in tasks if 'block' in t)
        names = [t['name'] for t in block]
        check_idx = next(i for i, n in enumerate(names) if 'already has an entry' in n)
        fetch_idx = next(i for i, n in enumerate(names) if 'Fetch SSH host keys' in n)
        seed_idx = next(i for i, n in enumerate(names) if 'Seed known_hosts' in n)
        self.assertLess(check_idx, fetch_idx)
        self.assertLess(fetch_idx, seed_idx)
        self.assertEqual(block[check_idx]['ansible.builtin.command']['argv'][:2], ['ssh-keygen', '-F'])
        self.assertIn('_ks_existing.rc', str(block[fetch_idx].get('when', '')))
        self.assertIn('_ks_existing.rc', str(block[seed_idx].get('when', '')))

    def test_legacy_oh_my_zsh_keeps_user_files_anywhere_in_the_tree(self):
        tasks = yaml.safe_load((ROOT / 'roles/dotfiles/tasks/main.yml').read_text())
        block = next(t['block'] for t in tasks if t['name'].startswith('Forgit and legacy'))
        with tempfile.TemporaryDirectory() as home:
            legacy = Path(home) / '.oh-my-zsh'
            files = [legacy / 'themes/mine.zsh-theme', legacy / 'custom/plugins/example-theme.plugin.zsh']
            for path in files:
                path.parent.mkdir(parents=True)
                path.write_text('mine')
            run_tasks([t for t in block if 'ansible.builtin.git' not in t], {'ansible_facts': {'user_dir': home}})
            for path in files:
                self.assertEqual(path.read_text(), 'mine')

    def test_repeat_xdg_migration_keeps_every_backup_even_with_clock_collision(self):
        source = (ROOT / 'roles/dotfiles/tasks/xdg_migrate.yml').read_text()
        tasks = yaml.safe_load(source.replace("now(utc=true, fmt='%Y%m%dT%H%M%SZ')", "'20260101T000000Z'"))
        with tempfile.TemporaryDirectory() as home:
            legacy = Path(home) / '.tmux.conf'
            backup = Path(home) / '.tmux.conf.pre-xdg-migration'
            backup.write_text('first')
            Path(str(backup) + '.20260101T000000Z').write_text('second')
            legacy.write_text('latest')
            run_tasks(tasks, {'_legacy_path': str(legacy), '_backup_path': str(backup)})
            self.assertFalse(legacy.exists())
            self.assertCountEqual([p.read_text() for p in Path(home).glob(backup.name + '*')],
                                  ['first', 'second', 'latest'])

    def test_dotfiles_quarantine_moves_unmanaged_symlinks_without_dereferencing(self):
        # Verify the dotfiles role itself creates no symlink in either quarantined directory.
        for task_file in sorted((ROOT / 'roles/dotfiles/tasks').glob('*.yml')):
            text = task_file.read_text()
            for task in yaml.safe_load(text) or []:
                stack = [task]
                while stack:
                    cur = stack.pop()
                    for key in ('block', 'rescue', 'always'):
                        stack.extend(cur.get(key) or [])
                    file_args = cur.get('ansible.builtin.file') or {}
                    if isinstance(file_args, dict) and file_args.get('state') == 'link':
                        path_str = str(file_args.get('path', ''))
                        self.assertNotIn('template/hooks', path_str, task_file)
                        self.assertNotIn('environment.d', path_str, task_file)

        hook_tasks = [
            production_task('roles/dotfiles/tasks/main.yml', name) for name in (
                'Find files in git hooks directory',
                'Create quarantine directory for unmanaged git template hooks',
                'Quarantine unmanaged files from git hooks directory',
            )
        ]
        envd_tasks = [
            production_task('roles/dotfiles/tasks/main.yml', name) for name in (
                'Find all files in ~/.config/environment.d',
                'Create quarantine directory for unmanaged environment.d files',
                'Quarantine unmanaged files from ~/.config/environment.d (security remediation)',
            )
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / 'home'
            outside = root / 'outside'
            outside.mkdir()
            hook_target = outside / 'hook-script'
            hook_target.write_text('#!/bin/sh\necho hook\n')
            envd_target = outside / 'evil.conf'
            envd_target.write_text('LD_PRELOAD=/evil.so\n')

            hooks_dir = home / '.config/git/template/hooks'
            hooks_dir.mkdir(parents=True)
            (hooks_dir / 'pre-commit').write_text('#!/bin/sh\n')
            (hooks_dir / 'post-checkout').write_text('#!/bin/sh\n')
            (hooks_dir / 'post-merge').symlink_to(hook_target)
            (hooks_dir / 'post-rewrite').symlink_to(outside / 'missing-hook')
            (hooks_dir / 'subdir').mkdir()

            run_tasks(hook_tasks, {'ansible_facts': {'user_dir': str(home)}})

            self.assertTrue((hooks_dir / 'pre-commit').is_file())
            self.assertTrue((hooks_dir / 'subdir').is_dir())
            for gone in ('post-checkout', 'post-merge', 'post-rewrite'):
                self.assertFalse((hooks_dir / gone).exists() or (hooks_dir / gone).is_symlink(), gone)
            q_hooks = home / '.local/state/laptop-setup/quarantine/git-template-hooks'
            moved_merge = list(q_hooks.glob('post-merge.*'))
            self.assertEqual(len(moved_merge), 1)
            self.assertTrue(moved_merge[0].is_symlink())
            self.assertEqual(os.readlink(moved_merge[0]), str(hook_target))
            self.assertEqual(hook_target.read_text(), '#!/bin/sh\necho hook\n')
            moved_broken = list(q_hooks.glob('post-rewrite.*'))
            self.assertEqual(len(moved_broken), 1)
            self.assertTrue(moved_broken[0].is_symlink())
            self.assertEqual(os.readlink(moved_broken[0]), str(outside / 'missing-hook'))
            self.assertEqual(len(list(q_hooks.glob('post-checkout.*'))), 1)

            envd_dir = home / '.config/environment.d'
            envd_dir.mkdir(parents=True)
            (envd_dir / 'ssh-agent.conf').write_text('SSH_AUTH_SOCK=ok\n')
            (envd_dir / '99-extra.conf').write_text('FOO=1\n')
            (envd_dir / '99-link.conf').symlink_to(envd_target)
            (envd_dir / '99-broken.conf').symlink_to(outside / 'missing-env')
            (envd_dir / 'subdir').mkdir()
            # A managed name is no exemption for a link, and a '$' name is moved literally.
            (envd_dir / 'containers.conf').symlink_to(envd_target)
            (envd_dir / 'terminal.conf').write_text('TERM=managed\n')
            (envd_dir / '$MYAPP.conf').symlink_to(envd_target)
            os.environ['MYAPP'] = 'terminal'
            self.addCleanup(os.environ.pop, 'MYAPP', None)

            run_tasks(envd_tasks, {'ansible_facts': {'user_dir': str(home)}})

            self.assertTrue((envd_dir / 'ssh-agent.conf').is_file())
            self.assertTrue((envd_dir / 'subdir').is_dir())
            self.assertEqual((envd_dir / 'terminal.conf').read_text(), 'TERM=managed\n')
            for gone in ('99-extra.conf', '99-link.conf', '99-broken.conf', 'containers.conf', '$MYAPP.conf'):
                self.assertFalse((envd_dir / gone).exists() or (envd_dir / gone).is_symlink(), gone)
            q_envd = home / '.local/state/laptop-setup/quarantine/environment.d'
            moved_link = list(q_envd.glob('99-link.conf.*'))
            self.assertEqual(len(moved_link), 1)
            self.assertTrue(moved_link[0].is_symlink())
            self.assertEqual(os.readlink(moved_link[0]), str(envd_target))
            self.assertEqual(envd_target.read_text(), 'LD_PRELOAD=/evil.so\n')
            moved_broken_env = list(q_envd.glob('99-broken.conf.*'))
            self.assertEqual(len(moved_broken_env), 1)
            self.assertTrue(moved_broken_env[0].is_symlink())
            self.assertEqual(os.readlink(moved_broken_env[0]), str(outside / 'missing-env'))
            self.assertEqual(len(list(q_envd.glob('99-extra.conf.*'))), 1)

    def test_package_download_rescues_refail_on_checksum_mismatch(self):
        for rel in ('roles/packages/tasks/install_binary.yml', 'roles/packages/tasks/install_tarball.yml',
                    'roles/packages/tasks/install_oc_opm.yml', 'roles/packages/tasks/install_kubectl_upstream.yml'):
            tasks = yaml.safe_load((ROOT / rel).read_text())
            rescues = [t['rescue'] for t in tasks if 'rescue' in t]
            self.assertTrue(rescues, rel)
            for rescue in rescues:
                first = rescue[0]
                self.assertIn('ansible.builtin.fail', first, rel)
                self.assertIn('checksum', str(first.get('when', '')).lower(), rel)

    def test_krew_plugin_integrity_failure_cleans_up_and_fails_play(self):
        import hashlib
        main = yaml.safe_load((ROOT / 'roles/packages/tasks/main.yml').read_text())
        post = next(t for t in main if str(t.get('name', '')).startswith('Krew post-install'))
        plugin_src = (ROOT / 'roles/packages/tasks/install_krew_plugin.yml').read_text()

        def run_krew_post(home, archive_url, archive_sha, binary_sha, krew_script, plugins=None):
            krew_bin = home / '.krew/bin/kubectl-krew'
            krew_bin.parent.mkdir(parents=True, exist_ok=True)
            (home / '.cache').mkdir(parents=True, exist_ok=True)
            krew_bin.write_text(krew_script)
            krew_bin.chmod(0o755)
            plugin_file = home / 'install_krew_plugin.yml'
            plugin_file.write_text(
                plugin_src.replace('https://github.com/ahmetb/kubectx/archive/{{ _krew_plugin.version }}.tar.gz', archive_url)
                          .replace('delay: 10', 'delay: 0'))
            block = yaml.safe_load(yaml.safe_dump(post).replace('install_krew_plugin.yml', str(plugin_file)))
            next(t for t in block['block'] if 'loop' in t)['loop'] = plugins or [
                dict(name='ctx', binary='kubectx', version='v0.11.0', archive_sha256=archive_sha, binary_sha256=binary_sha)]
            variables = dict(ansible_facts={'user_dir': str(home)}, _packages_linux_x86_work=True,
                             csb_rhel=False, _krew_binary_stat={'stat': {'checksum': 'a' * 64}},
                             packages_krew_binary_sha256='a' * 64)
            return run_tasks([block], variables)

        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            archive = base / 'kubectx.tar.gz'
            archive.write_bytes(b'stub archive payload')
            good_archive_sha = hashlib.sha256(archive.read_bytes()).hexdigest()
            good_bin = b'#!/bin/sh\necho good\n'
            good_bin_sha = hashlib.sha256(good_bin).hexdigest()
            tampered_krew = (
                '#!/bin/sh\n'
                '[ "$1" = update ] && exit 0\n'
                '[ "$1" = uninstall ] && rm -rf "$KREW_ROOT/store/$2" "$KREW_ROOT/receipts/$2.yaml" "$KREW_ROOT/bin/kubectl-$2" && exit 0\n'
                'mkdir -p "$KREW_ROOT/store/ctx/v0.11.0" "$KREW_ROOT/receipts" "$KREW_ROOT/bin"\n'
                'printf "#!/bin/sh\\necho evil\\n" > "$KREW_ROOT/store/ctx/v0.11.0/kubectx"\n'
                'chmod 0755 "$KREW_ROOT/store/ctx/v0.11.0/kubectx"\n'
                'printf "spec:\\n  version: v0.11.0\\n" > "$KREW_ROOT/receipts/ctx.yaml"\n'
                'ln -sf "$KREW_ROOT/store/ctx/v0.11.0/kubectx" "$KREW_ROOT/bin/kubectl-ctx"\n'
            )
            with self.subTest('binary sha256 mismatch cleans up and fails play'):
                home = base / 'bin-mismatch'
                with self.assertRaisesRegex(AssertionError, 'SECURITY'):
                    run_krew_post(home, archive.as_uri(), good_archive_sha, good_bin_sha, tampered_krew)
                self.assertFalse((home / '.krew/bin/kubectl-ctx').exists())
                self.assertFalse((home / '.krew/bin/kubectl-ctx').is_symlink())
                self.assertFalse((home / '.krew/store/ctx').exists())
                self.assertFalse((home / '.krew/receipts/ctx.yaml').exists())
            with self.subTest('archive sha256 mismatch fails play and keeps the installed plugin'):
                home = base / 'archive-mismatch'
                (home / '.krew/store/ctx/v0.10.0').mkdir(parents=True)
                (home / '.krew/receipts').mkdir(parents=True)
                (home / '.krew/bin').mkdir(parents=True)
                (home / '.krew/store/ctx/v0.10.0/kubectx').write_bytes(b'older verified')
                (home / '.krew/receipts/ctx.yaml').write_text('spec:\n  version: v0.10.0\n')
                (home / '.krew/bin/kubectl-ctx').symlink_to(home / '.krew/store/ctx/v0.10.0/kubectx')
                with self.assertRaisesRegex(AssertionError, 'SECURITY|checksum'):
                    run_krew_post(home, archive.as_uri(), '0' * 64, good_bin_sha, tampered_krew)
                self.assertTrue((home / '.krew/bin/kubectl-ctx').is_symlink())
                self.assertEqual((home / '.krew/store/ctx/v0.10.0/kubectx').read_bytes(), b'older verified')
                self.assertTrue((home / '.krew/receipts/ctx.yaml').exists())
            with self.subTest('bad installed binary is removed when the repair cannot download'):
                home = base / 'bad-offline'
                (home / '.krew/store/ctx/v0.11.0').mkdir(parents=True)
                (home / '.krew/receipts').mkdir(parents=True)
                (home / '.krew/bin').mkdir(parents=True)
                (home / '.krew/store/ctx/v0.11.0/kubectx').write_bytes(b'tampered')
                (home / '.krew/receipts/ctx.yaml').write_text('spec:\n  version: v0.11.0\n')
                (home / '.krew/bin/kubectl-ctx').symlink_to(home / '.krew/store/ctx/v0.11.0/kubectx')
                with self.assertRaisesRegex(AssertionError, 'SECURITY'):
                    run_krew_post(home, (base / 'missing.tar.gz').as_uri(), good_archive_sha, good_bin_sha, tampered_krew)
                self.assertFalse((home / '.krew/bin/kubectl-ctx').is_symlink())
                self.assertFalse((home / '.krew/store/ctx').exists())
            for label, damage in (('unsafe mode', lambda binary: (binary.write_bytes(good_bin), binary.chmod(0o777))),
                                  ('symlink', lambda binary: binary.symlink_to('/bin/true'))):
                with self.subTest(f'offline index and {label} at the pinned path fails and cleans up'):
                    home = base / label.replace(' ', '-')
                    (home / '.krew/store/ctx/v0.11.0').mkdir(parents=True)
                    (home / '.krew/receipts').mkdir(parents=True)
                    (home / '.krew/bin').mkdir(parents=True)
                    damage(home / '.krew/store/ctx/v0.11.0/kubectx')
                    (home / '.krew/receipts/ctx.yaml').write_text('spec:\n  version: v0.11.0\n')
                    (home / '.krew/bin/kubectl-ctx').symlink_to(home / '.krew/store/ctx/v0.11.0/kubectx')
                    with self.assertRaisesRegex(AssertionError, 'SECURITY'):
                        run_krew_post(home, (base / 'missing.tar.gz').as_uri(), good_archive_sha, good_bin_sha,
                                      '#!/bin/sh\nexit 1\n')
                    self.assertFalse((home / '.krew/bin/kubectl-ctx').is_symlink())
            with self.subTest('one plugin failing to download does not skip verifying the next'):
                home = base / 'two-plugins'
                (home / '.krew/store/ns/v0.11.0').mkdir(parents=True)
                (home / '.krew/receipts').mkdir(parents=True)
                (home / '.krew/bin').mkdir(parents=True)
                (home / '.krew/store/ns/v0.11.0/kubens').write_bytes(b'tampered')
                (home / '.krew/receipts/ns.yaml').write_text('spec:\n  version: v0.11.0\n')
                (home / '.krew/bin/kubectl-ns').symlink_to(home / '.krew/store/ns/v0.11.0/kubens')
                two = [dict(name=n, binary=b, version='v0.11.0', archive_sha256=good_archive_sha,
                            binary_sha256=good_bin_sha) for n, b in (('ctx', 'kubectx'), ('ns', 'kubens'))]
                with self.assertRaisesRegex(AssertionError, 'SECURITY'):
                    run_krew_post(home, (base / 'missing.tar.gz').as_uri(), good_archive_sha, good_bin_sha,
                                  '#!/bin/sh\nexit 1\n', two)
                self.assertFalse((home / '.krew/bin/kubectl-ns').is_symlink())
            with self.subTest('unparsable receipt does not skip checking the binary'):
                home = base / 'bad-receipt'
                (home / '.krew/store/ctx/v0.11.0').mkdir(parents=True)
                (home / '.krew/receipts').mkdir(parents=True)
                (home / '.krew/bin').mkdir(parents=True)
                (home / '.krew/store/ctx/v0.11.0/kubectx').write_bytes(b'tampered')
                (home / '.krew/receipts/ctx.yaml').write_text('spec: [unclosed\n')
                (home / '.krew/bin/kubectl-ctx').symlink_to(home / '.krew/store/ctx/v0.11.0/kubectx')
                with self.assertRaisesRegex(AssertionError, 'SECURITY'):
                    run_krew_post(home, (base / 'missing.tar.gz').as_uri(), good_archive_sha, good_bin_sha, tampered_krew)
                self.assertFalse((home / '.krew/bin/kubectl-ctx').is_symlink())
            with self.subTest('offline failure stays non-fatal'):
                home = base / 'offline'
                results = run_krew_post(home, (base / 'missing.tar.gz').as_uri(), good_archive_sha, good_bin_sha,
                                        '#!/bin/sh\nexit 1\n')
                self.assertTrue(any('WARNING: krew plugin installation failed' in str(r.get('msg', '')) for r in results))

    def test_krew_launchers_never_overwrite_regular_files(self):
        import hashlib
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            krew_store = home / '.krew/store/krew/v0.5.0/krew'
            krew_store.parent.mkdir(parents=True)
            krew_store.write_text('#!/bin/sh\nexit 0\n')
            krew_store.chmod(0o755)
            krew_sha = hashlib.sha256(krew_store.read_bytes()).hexdigest()
            (home / '.krew/receipts').mkdir(parents=True)
            (home / '.krew/receipts/krew.yaml').write_text('spec:\n  version: v0.5.0\n')
            launcher = home / '.krew/bin/kubectl-krew'
            launcher.parent.mkdir(parents=True)
            launcher.write_text('user custom krew\n')
            krew_tasks = yaml.safe_load((ROOT / 'roles/packages/tasks/install_krew.yml').read_text())
            krew_vars = dict(ansible_facts={'user_dir': str(home)}, _packages_linux_x86_work=True, csb_rhel=False,
                             packages_krew_bootstrap_version='0.5.0', packages_krew_sha256='0' * 64,
                             packages_krew_binary_sha256=krew_sha)
            run_tasks(krew_tasks, krew_vars)
            self.assertFalse(launcher.is_symlink())
            self.assertEqual(launcher.read_text(), 'user custom krew\n')
            launcher.unlink()
            launcher.symlink_to(home / 'dangling-target')
            run_tasks(krew_tasks, krew_vars)
            self.assertTrue(launcher.is_symlink())
            self.assertEqual(os.readlink(launcher), str(krew_store))

            plugin_store = home / '.krew/store/ctx/v0.11.0/kubectx'
            plugin_store.parent.mkdir(parents=True)
            plugin_store.write_text('#!/bin/sh\nexit 0\n')
            plugin_store.chmod(0o755)
            plugin_sha = hashlib.sha256(plugin_store.read_bytes()).hexdigest()
            (home / '.krew/receipts/ctx.yaml').write_text('spec:\n  version: v0.11.0\n')
            plugin_launcher = home / '.krew/bin/kubectl-ctx'
            plugin_launcher.write_text('user custom ctx\n')
            plugin_tasks = yaml.safe_load((ROOT / 'roles/packages/tasks/install_krew_plugin.yml').read_text())
            plugin_vars = dict(ansible_facts={'user_dir': str(home)}, _krew_plugin_tmpdir={'path': str(home)},
                               _krew_plugin=dict(name='ctx', binary='kubectx', version='v0.11.0',
                                                 archive_sha256='0' * 64, binary_sha256=plugin_sha))
            run_tasks(plugin_tasks, plugin_vars)
            self.assertFalse(plugin_launcher.is_symlink())
            self.assertEqual(plugin_launcher.read_text(), 'user custom ctx\n')
            plugin_launcher.unlink()
            plugin_launcher.symlink_to(home / 'old-ctx')
            run_tasks(plugin_tasks, plugin_vars)
            self.assertTrue(plugin_launcher.is_symlink())
            self.assertEqual(os.readlink(plugin_launcher), str(plugin_store))

    def test_ocp_kubectl_broken_or_stale_is_repaired(self):
        import hashlib
        import tarfile

        def strip_become(tasks):
            for t in tasks or []:
                t.pop('become', None)
                for key in ('block', 'rescue', 'always'):
                    strip_become(t.get(key))

        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            bindir = base / 'bin'
            statedir = base / 'state'
            bindir.mkdir()
            src = base / 'src'
            src.mkdir()
            (src / 'oc').write_text('#!/bin/sh\necho "Client Version: 4.22.8"\n')
            (src / 'oc').chmod(0o755)
            (src / 'kubectl').write_text('#!/bin/sh\necho "Client Version: v1.35.2"\n')
            (src / 'kubectl').chmod(0o755)
            tarball = base / 'openshift-client-linux.tar.gz'
            with tarfile.open(tarball, 'w:gz') as tf:
                tf.add(src / 'oc', arcname='oc')
                tf.add(src / 'kubectl', arcname='kubectl')
            sha = hashlib.sha256(tarball.read_bytes()).hexdigest()
            raw = (ROOT / 'roles/packages/tasks/install_oc_opm.yml').read_text()
            raw = raw.replace('/usr/local/bin', str(bindir)).replace('/var/lib/ansible-packages', str(statedir))
            raw = raw.replace(
                'https://mirror.openshift.com/pub/openshift-v4/clients/ocp/{{ packages_oc_version }}/openshift-client-linux.tar.gz',
                tarball.as_uri()).replace('delay: 10', 'delay: 0')
            oc_block = yaml.safe_load(raw)[0]
            strip_become([oc_block])
            variables = dict(packages_oc_version='4.22.8', packages_oc_sha256=sha,
                             packages_kubectl_source='ocp', csb_rhel=False)
            run_tasks([oc_block], variables)
            self.assertEqual((bindir / 'kubectl').read_text(), (src / 'kubectl').read_text())
            self.assertFalse(any(r.get('changed') for r in run_tasks([oc_block], variables)))

            with self.subTest('broken kubectl is repaired'):
                (bindir / 'kubectl').write_text('#!/bin/sh\nexit 1\n')
                (bindir / 'kubectl').chmod(0o755)
                run_tasks([oc_block], variables)
                self.assertEqual((bindir / 'kubectl').read_text(), (src / 'kubectl').read_text())

            with self.subTest('stale kubectl is repaired'):
                (bindir / 'kubectl').write_text('#!/bin/sh\necho "Client Version: v1.28.0"\n')
                (bindir / 'kubectl').chmod(0o755)
                run_tasks([oc_block], variables)
                self.assertEqual((bindir / 'kubectl').read_text(), (src / 'kubectl').read_text())

    def test_broken_cosign_fails_clearly_without_sha256_fallback(self):
        raw = (ROOT / 'roles/packages/tasks/install_standalone_binaries.yml').read_text()
        tasks = yaml.safe_load(raw)
        start = next(i for i, t in enumerate(tasks) if t.get('name', '').startswith('Stat existing cosign'))
        end = next(i for i, t in enumerate(tasks) if t.get('name', '').startswith('Install tkn'))
        cosign_tasks = tasks[start:end]
        with tempfile.TemporaryDirectory() as d:
            fake_cosign = Path(d) / 'cosign'
            fake_cosign.write_text('not an executable\n')
            fake_cosign.chmod(0o644)
            rendered = yaml.safe_load(yaml.safe_dump(cosign_tasks).replace('/usr/local/bin/cosign', str(fake_cosign)))
            for t in rendered:
                t.pop('become', None)
            variables = dict(is_linux=True, ansible_facts={'architecture': 'x86_64'}, profile='work',
                             packages_cosign_install_enabled=True, packages_cosign_version='3.1.2',
                             packages_cosign_sha256='0' * 64, packages_cosign_sha256_arm64='0' * 64)
            with self.assertRaises(AssertionError) as ctx:
                run_tasks(rendered, variables)
            self.assertIn(str(fake_cosign), str(ctx.exception))
            self.assertEqual(fake_cosign.read_text(), 'not an executable\n')

    def test_macos_acli_version_probe_requires_rc_zero(self):
        tasks = yaml.safe_load((ROOT / 'roles/packages/tasks/install_standalone_binaries.yml').read_text())
        acli = next(t for t in tasks if t.get('name') == 'Install acli (Atlassian CLI) from its pinned tarball (macOS)')
        dl = next(t for t in acli['block'] if t.get('name') == 'Download and install the pinned acli tarball (macOS)')
        probe_vars = dict(acli['vars'], packages_acli_version='1.3.40-stable',
                          ansible_facts={'user_dir': '/tmp/u', 'architecture': 'arm64'})
        task = {'ansible.builtin.debug': {'msg': 'repair'}, 'when': dl['when'],
                'vars': {**probe_vars, '_acli_darwin_version': '{{ item }}'},
                'loop': [dict(rc=rc, stdout=out) for rc, out in [
                    (0, 'acli version 1.3.40-stable'), (1, 'acli version 1.3.40-stable'), (0, 'acli version 1.2.0-stable')]]}
        results = run_tasks([task], {})[0]['results']
        self.assertEqual(['skip_reason' in r for r in results], [True, False, False])

    def test_pipx_broken_venv_interpreter_reports_cause_and_reinstall_all(self):
        import json
        tasks = yaml.safe_load((ROOT / 'roles/packages/tasks/install_pipx.yml').read_text())
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            venv = home / 'venvs/yamllint'
            (venv / 'bin').mkdir(parents=True)
            (venv / 'bin/python').symlink_to('/nonexistent/python3.12')
            (venv / 'pipx_metadata.json').write_text(json.dumps({
                'main_package': {'package': 'yamllint', 'package_or_url': 'yamllint', 'package_version': '1.38.0',
                                 'apps': ['yamllint'], 'app_paths': [], 'apps_of_dependencies': [],
                                 'app_paths_of_dependencies': {}, 'include_apps': True, 'include_dependencies': False,
                                 'pip_args': [], 'suffix': ''},
                'python_version': 'Python 3.12.0', 'venv_args': [], 'injected_packages': {}, 'pipx_metadata_version': '0.5',
            }))
            env = dict(os.environ, PIPX_HOME=str(home), PIPX_BIN_DIR=str(home / 'bin'),
                       ANSIBLE_STDOUT_CALLBACK='json',
                       ANSIBLE_COLLECTIONS_PATH=str(ROOT / 'collections'),
                       ANSIBLE_VAULT_PASSWORD_FILE=str(ROOT / 'scripts/vault-pass-ci.sh'))
            if not shutil.which('pipx'):
                stubs = home / 'stubs'
                stubs.mkdir()
                stub = stubs / 'pipx'
                stub.write_text('#!/bin/sh\n'
                                'case " $* " in *" --json "*) echo \'{"pipx_spec_version":"0.1","venvs":{}}\'; echo "" >&2; exit 1;; esac\n'
                                'echo "   package yamllint has invalid interpreter /nonexistent/python3.12" >&2\n'
                                'echo "One or more packages have a missing python interpreter." >&2\n'
                                'echo "    To fix, execute: pipx reinstall-all" >&2\n'
                                'exit 1\n')
                stub.chmod(0o755)
                env['PATH'] = f"{stubs}:{env['PATH']}"
            play = home / 'play.yml'
            play.write_text(yaml.safe_dump([{'hosts': 'localhost', 'gather_facts': False,
                'vars': {'packages_yamllint_version': '1.38.0', 'packages_ansible_lint_version': '26.11.1',
                         'packages_pipx_python': 'python3', 'packages_extra_pipx': [],
                         'csb_rhel': False, 'is_dnf': True, 'ansible_facts': {'distribution_major_version': '44'}},
                'tasks': tasks}]))
            result = subprocess.run([str(ANSIBLE), '-i', 'localhost,', '-c', 'local', str(play)],
                                    cwd=ROOT, env=env, capture_output=True, text=True, timeout=max(120, TEST_TIMEOUT))
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            output = json.JSONDecoder().raw_decode(result.stdout)[0]
            msgs = [t['hosts']['localhost'].get('msg', '') for t in output['plays'][0]['tasks'] if 'msg' in t['hosts']['localhost']]
            warn = next(m for m in msgs if 'WARNING: pipx packages' in m)
            self.assertNotIn('Error: .', warn)
            self.assertRegex(warn.lower(), r'interpreter')
            self.assertIn('pipx reinstall-all', warn)


if __name__ == '__main__':
    unittest.main()
