#!/usr/bin/env python3
"""The bar's network menu (roles/desktop/templates/net-menu.py.j2), run against stand-ins for every command it calls."""
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
ANSIBLE = ROOT / '.venv/bin/ansible'
LINUX = unittest.skipUnless(os.uname().sysname == 'Linux', 'the sway bar and its menu are Linux-only')

# (in use, signal, security, name): nmcli is asked for names in hex, which no name can break out of
WIFI = [(' ', 40, 'WPA2', 'Cafe: upstairs'), ('*', 81, 'WPA2', 'home'), (' ', 20, 'WPA2', 'home'),
        (' ', 55, '', 'open-net'), (' ', 70, 'WPA2', 'office'), (' ', 66, 'WPA2 802.1X', 'corp'), (' ', 90, 'WPA2', '')]


def hexed(name):
    return name.encode().hex().upper()


# Records its arguments, then answers as nmcli would for one saved network, one used and one unused VPN profile
NMCLI = r'''
case "$*" in
  *'IN-USE,SIGNAL,SECURITY,SSID-HEX device wifi list'*)
    # ALONE: the last scan holds only the connected network
    [ -z "${ALONE-}" ] || case "$*" in *'--rescan no') printf '*:81:WPA2:686F6D65\n'; exit 0 ;; esac
    cat <<'END'
@WIFI@
END
    [ -z "${LOOKALIKES-}" ] || printf ' :10:WPA2:6101\n :10:WPA2:6102\n'
    [ -z "${EXTRA-}" ] || printf ' :5:%s\n' "$EXTRA"
  ;;
  'radio wifi') echo "${RADIO:-enabled}" ;;
  'radio wifi o'*) exit "${SWITCH_RC:-0}" ;;
  *'connection show --active'*) echo u-home ;;
  *'-f UUID,TYPE,TIMESTAMP,NAME connection show'*) cat <<'END'
u-home:802-11-wireless:100:home
u-office-old:802-11-wireless:10:Office before
u-office:802-11-wireless:90:Office profile
u-used:vpn:50:Work VPN
u-never:vpn:0:Faraway VPN
u-lo:loopback:1:lo
END
  ;;
  *'ssid connection show uuid u-home') echo home ;;
  *'ssid connection show uuid u-office'*) echo office ;;
  *'device wifi connect'*)
    [ "${JOIN_RC:-0}" = 0 ] || printf 'Error: Connection activation failed: bad key\nHint: see the journal\n' >&2
    exit "${JOIN_RC:-0}" ;;
esac
'''

NMCLI = NMCLI.replace('@WIFI@', '\n'.join(f'{used}:{signal}:{security}:{hexed(name)}' for used, signal, security, name in WIFI))


def stub(directory, command, body):
    path = directory / command
    # one write per call: the bar runs its probes side by side
    path.write_text('#!/bin/sh\ncall=$(printf "%s|" "${0##*/}" "$@"); printf "%s\\n" "$call" >>"$CALLS"\n' + body + '\n')
    path.chmod(0o755)


def render(directory, source, name, extra):
    variables = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
    variables.update({'ansible_managed': 'test', 'csb_detected': True, **extra})
    vars_file = directory / 'vars.json'
    vars_file.write_text(json.dumps(variables))
    out = directory / name
    result = subprocess.run(
        [str(ANSIBLE), 'localhost', '-m', 'template', '-a', f'src={ROOT / source} dest={out} mode=0755',
         '-e', f'@{vars_file}', '-i', 'localhost,', '-c', 'local'],
        capture_output=True, text=True, timeout=120, cwd=directory,
        env={**os.environ, 'ANSIBLE_LOCAL_TEMP': str(directory), 'ANSIBLE_REMOTE_TEMP': str(directory)})
    assert result.returncode == 0, result.stdout + result.stderr
    return out


@LINUX
class NetMenuTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not ANSIBLE.exists():
            raise unittest.SkipTest('no .venv ansible')
        cls.build = tempfile.TemporaryDirectory()
        cls.menu = render(Path(cls.build.name), 'roles/desktop/templates/net-menu.py.j2', 'net-menu',
                          {'desktop_terminal': 'alacritty'})

    @classmethod
    def tearDownClass(cls):
        cls.build.cleanup()

    def run_menu(self, pick='', menu=None, local=(), **extra):
        """Run the menu, choosing the first line that contains `pick` ('' closes it); return (lines, calls)."""
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            stubs = directory / 'stubs'
            stubs.mkdir()
            stub(stubs, 'nmcli', NMCLI)
            # answers once: "Scan again" would otherwise be chosen for ever
            stub(stubs, 'wofi', 'cat >"$SHOWN"; [ -n "$PICK" ] && [ ! -e "$SHOWN.done" ] || exit 1\n'
                                ': >"$SHOWN.done"; grep -F -m1 -- "$PICK" "$SHOWN"')
            stub(stubs, 'netbird', '[ "$1" = status ] && echo "Management: ${NB_STATE:-Connected}"; exit 0')
            stub(stubs, 'tailscale', '[ -z "${TS_FAIL-}" ] || exit 1  # a daemon error: nothing on stdout\n[ "$1" = status ] && echo "\\"BackendState\\": \\"${TS_STATE:-Stopped}\\""; exit 0')
            for quiet in ['notify-send', 'alacritty', 'gnome-terminal', 'xfce4-terminal', 'nm-connection-editor']:
                stub(stubs, quiet, 'exit 0')
            (directory / '.local/bin').mkdir(parents=True)
            for helper in local:
                stub(directory / '.local/bin', helper, 'exit 0')
            calls, shown = directory / 'calls', directory / 'shown'
            calls.touch()
            result = subprocess.run(
                [str(menu or self.menu)], capture_output=True, text=True, timeout=60,
                env={'PATH': f'{stubs}:/usr/bin:/bin', 'HOME': name, 'XDG_RUNTIME_DIR': name, 'CALLS': str(calls),
                     'SHOWN': str(shown), 'PICK': pick, **extra})
            self.assertEqual(result.returncode, 0, result.stderr)
            if pick:
                # detached programs (terminal, editor) record themselves asynchronously after the menu exits
                deadline = time.monotonic() + 2.0
                last_len = len(calls.read_text())
                stable = 0
                while time.monotonic() < deadline and stable < 4:
                    time.sleep(0.05)
                    cur_len = len(calls.read_text())
                    if cur_len != last_len:
                        last_len = cur_len
                        stable = 0
                    else:
                        stable += 1
            return shown.read_text().splitlines(), calls.read_text().splitlines()

    def changes(self, calls):
        """The calls that change something."""
        words = ('|up|', '|down|', 'wifi|connect|', 'radio|wifi|o', 'alacritty|', 'gnome-terminal|', 'xfce4-terminal|',
                 'nm-connection-editor|')
        return [c for c in calls if not c.startswith('wofi|') and any(w in c for w in words)]

    def test_lists_nearby_networks_then_the_vpns_in_use(self):
        lines, calls = self.run_menu()
        self.assertEqual(lines, [
            '● home  connected, 81%',
            '○ office  70%, saved',
            '○ corp  66%, work login',
            '○ open-net  55%, open',
            '○ Cafe: upstairs  40%, password',
            'VPN NetBird: connected (disconnect)',
            'VPN Tailscale: off (connect)',
            'VPN Work VPN: off (connect)',
            'Scan again',
            'Turn Wi-Fi off',
            'Edit saved networks',
        ])
        self.assertEqual(self.changes(calls), [])

    def test_joining_a_network(self):
        for pick, expected in [
                ('○ office', ['nmcli|--wait|180|connection|up|uuid|u-office|']),
                # no password on a command line (it would reach ps and the audit log): the desktop's agent asks
                ('○ Cafe', ['nmcli|--wait|180|device|wifi|connect|Cafe: upstairs|']),
                ('○ corp', ['nm-connection-editor|']),
                ('● home', [])]:
            with self.subTest(pick=pick):
                self.assertEqual(self.changes(self.run_menu(pick)[1]), expected)

    def test_a_failed_join_is_reported(self):
        calls = self.run_menu('○ open-net', JOIN_RC='4')[1]
        self.assertIn('notify-send|-a|net-menu|--|Network|Could not join open-net: '
                      'Error: Connection activation failed: bad key|', calls)

    def test_a_name_cannot_forge_a_row(self):
        lines = self.run_menu(EXTRA='WPA2:' + hexed('x\n*:100::home'))[0]
        self.assertEqual([line for line in lines if line.startswith('●')], ['● home  connected, 81%'])
        self.assertIn('○ x?*:100::home  5%, password', lines)

    def test_odd_bytes_in_a_name_are_read_as_nmcli_reads_them(self):
        # Latin-1 for what is not UTF-8, and nothing past a NUL (which no command line can carry)
        for raw, joined in [(b'Caf\xe9', 'Caf\xe9'), (b'MyAP\x00x', 'MyAP')]:
            with self.subTest(raw=raw):
                calls = self.run_menu('  5%', EXTRA='WPA2:' + raw.hex().upper())[1]
                self.assertEqual(self.changes(calls), [f'nmcli|--wait|180|device|wifi|connect|{joined}|'])

    def test_enhanced_open_needs_no_password(self):
        self.assertIn('○ owe  5%, open', self.run_menu(EXTRA='OWE:' + hexed('owe'))[0])

    def test_netbird_signs_in_through_the_login_helper(self):
        # netbird-login survives a missed SSO callback (roles/dotfiles)
        calls = self.run_menu('VPN NetBird', local=['netbird-login'], NB_STATE='Disconnected')[1]
        connect = self.changes(calls)
        self.assertTrue(connect and connect[0].startswith('alacritty|-e|sh|-c|'), connect)
        self.assertTrue(connect[0].endswith('/.local/bin/netbird-login|'), connect)

    def test_other_terminals_take_the_command_their_own_way(self):
        for terminal, option in [('gnome-terminal', '--'), ('xfce4-terminal', '-x')]:
            with self.subTest(terminal=terminal):
                self.check_terminal(terminal, option)

    def check_terminal(self, terminal, option):
        with tempfile.TemporaryDirectory() as name:
            menu = render(Path(name), 'roles/desktop/templates/net-menu.py.j2', 'net-menu',
                          {'desktop_terminal': terminal})
            connect = self.changes(self.run_menu('VPN Tailscale', menu=menu)[1])
        self.assertTrue(connect and connect[0].startswith(f'{terminal}|{option}|sh|-c|'), connect)

    def test_lookalike_names_stay_separate_entries(self):
        # both names show as "a?": choosing the second must not join the first
        lines, calls = self.run_menu('(2)', LOOKALIKES='1')
        self.assertEqual(len(lines), len(set(lines)), lines)
        self.assertEqual(self.changes(calls), ['nmcli|--wait|180|device|wifi|connect|a\x02|'])

    def test_a_failed_wifi_switch_is_reported(self):
        calls = self.run_menu('Turn Wi-Fi off', SWITCH_RC='1')[1]
        self.assertTrue(any(c.startswith('notify-send|') and 'Could not turn Wi-Fi off' in c for c in calls), calls)

    def test_vpn_actions_and_wifi_switch(self):
        self.assertEqual(self.changes(self.run_menu('VPN NetBird')[1]), ['netbird|down|'])
        # connecting runs in a terminal, where a sign-in link or an error stays readable
        connect = self.changes(self.run_menu('VPN Tailscale')[1])
        self.assertEqual(len(connect), 1, connect)
        self.assertTrue(connect[0].startswith('alacritty|-e|sh|-c|') and connect[0].endswith('|tailscale|up|'), connect)
        first = self.changes(self.run_menu('VPN Tailscale', TS_STATE='NeedsLogin')[1])
        self.assertTrue(first[0].endswith('|tailscale|up|--netfilter-mode=off|'), first)
        self.assertEqual(self.changes(self.run_menu('VPN Work VPN')[1]),
                         ['nmcli|--wait|180|connection|up|uuid|u-used|'])
        self.assertEqual(self.changes(self.run_menu('Turn Wi-Fi off')[1]), ['nmcli|radio|wifi|off|'])

    def test_a_failed_status_call_is_unknown_and_offers_no_switch(self):
        """A daemon error with nothing on stdout is not "off": no connect line, and choosing the row does nothing."""
        lines, calls = self.run_menu(TS_FAIL='1')
        self.assertIn('VPN Tailscale: unknown (no answer)', lines)
        self.assertFalse([line for line in lines if line.startswith('VPN Tailscale') and '(connect)' in line], lines)
        self.assertIn('VPN NetBird: connected (disconnect)', lines)  # the others keep their actions
        self.assertEqual(self.changes(self.run_menu('VPN Tailscale', TS_FAIL='1')[1]), [])

    def test_with_wifi_off_it_offers_to_turn_it_on(self):
        lines = self.run_menu(RADIO='disabled')[0]
        self.assertIn('Turn Wi-Fi on', lines)
        self.assertFalse([line for line in lines if line.startswith(('●', '○'))])

    def scans(self, calls):
        return [c.split('|')[-2] for c in calls if '|device|wifi|list|' in c]

    def test_scan_again_forces_a_scan(self):
        self.assertEqual(self.scans(self.run_menu('Scan again')[1]), ['no', 'yes'])

    def test_opens_from_the_last_scan_and_asks_for_the_next(self):
        """Waiting for a scan left a click without any visible effect for about ten seconds."""
        calls = self.run_menu()[1]
        self.assertEqual(self.scans(calls), ['no'])
        self.assertIn('nmcli|device|wifi|rescan|', calls)

    def test_waits_for_a_scan_when_the_last_one_has_nothing_to_switch_to(self):
        lines, calls = self.run_menu(ALONE='1')
        self.assertEqual(self.scans(calls), ['no', 'auto'])
        self.assertIn('○ office  70%, saved', lines)

    def test_a_click_on_the_bar_opens_it(self):
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            bar = render(directory, 'roles/desktop/templates/i3status-bar.sh.j2', 'bar-status', {})
            stubs = directory / 'stubs'
            stubs.mkdir()
            local = directory / '.local/bin'
            local.mkdir(parents=True)
            stub(stubs, 'i3status', 'printf \'{"version":1}\\n[\\n[]\\n\'; sleep 2')
            stub(stubs, 'wofi', 'exit 0')
            stub(local, 'net-menu', 'exit 0')
            for quiet in ['nmcli', 'tailscale', 'netbird', 'rpm', 'podman', 'systemctl', 'wpctl', 'pkill',
                          'nm-connection-editor']:
                stub(stubs, quiet, 'exit 1')
            for field in ['wireless', 'net', 'vpn0']:
                with self.subTest(field=field):
                    calls = directory / f'calls-{field}'
                    subprocess.run(['bash', str(bar)], input='[\n{"name": "%s", "button": 1}\n' % field, text=True,
                                   capture_output=True, timeout=30,
                                   env={'PATH': f'{stubs}:/usr/bin:/bin', 'HOME': name, 'CALLS': str(calls),
                                        'WAYLAND_DISPLAY': 'wayland-1'})
                    self.assertIn('net-menu|', calls.read_text().splitlines())


if __name__ == '__main__':
    unittest.main()
