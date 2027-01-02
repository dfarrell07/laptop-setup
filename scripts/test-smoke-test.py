#!/usr/bin/env python3
"""Check real Git reads, seeded files and personal-profile JSON without provisioning."""
import hashlib
import json
import os
import platform
import runpy
import re
import shlex
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import time
import shutil

import yaml

ROOT = Path(__file__).resolve().parent.parent
BASH = shutil.which('bash')


def only_tools(bin_dir, *names):
    """Link just these host tools into bin_dir: with PATH=bin_dir a slice sees no other host command (a real docker,
    brew or launchctl in /usr/bin would change its answer)."""
    bin_dir.mkdir(exist_ok=True)
    for name in names:
        (bin_dir / name).symlink_to(shutil.which(name))
    return bin_dir


def resource_hard_allows(n):
    import resource
    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    return hard == resource.RLIM_INFINITY or hard >= n


class SmokeTests(unittest.TestCase):
    def test_a_chrome_check_that_cannot_read_the_profiles_is_a_skip_not_a_warning(self):
        # macOS privacy (Full Disk Access) hides Chrome's data from the terminal: the check could not look, so it is
        # SKIP (machine-state: UNKNOWN, owner-todo: can't tell), not WARN, which owner-todo reads as an apply to run
        lines = [line for line in (ROOT / 'scripts/smoke-test.sh').read_text().splitlines() if '$_chrome_tcc"' in line]
        self.assertGreaterEqual(len(lines), 3)
        for line in lines:
            self.assertRegex(line, r'record "chrome-[a-z]+" "SKIP"', line)

    def test_firewall_port_authorization_is_not_a_negative_answer(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('    if [[ "$zone" == "drop" ]]; then\n      # Only check')
        end = source.index('    # Check permanent rule', start)
        helper_start = source.find('firewall_rule_check() {')
        helper = '' if helper_start < 0 else source[helper_start:source.index('\n}\n', helper_start) + 3]
        for code, reply, expected in [(0, 'yes', 'PASS'), (1, 'no', 'FAIL'),
                (253, 'Authorization failed.\n    Make sure polkit agent is running or run the application as superuser.', 'WARN'),
                (252, 'Error: NotAuthorizedException: Not Authorized', 'WARN'),
                (11, 'Error: ACCESS_DENIED: org.freedesktop.DBus.Error.AccessDenied', 'WARN')]:
            with self.subTest(code=code):
                script = ('record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\n'
                          'firewall-cmd() { echo "$REPLY" >&2; return "$RC"; }\n'
                          'zone=drop; _ssh_port=; _cfg_ssh_port=722; _csb_non_fedora=false\n'
                          + helper + source[start:end])
                run = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c', script],
                    env=dict(os.environ, RC=str(code), REPLY=reply), capture_output=True, text=True)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertTrue(run.stdout.startswith('firewall-ssh-port ' + expected), run.stdout)
                if expected == 'WARN':
                    self.assertIn('requires root', run.stdout)

    def test_denied_default_firewall_query_has_no_failures(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  # Firewall default zone = drop')
        end = source.index('  # Verify sshd is enabled', start)
        helper_start = source.index('firewall_rule_check() {')
        helper = source[helper_start:source.index('\n}\n', helper_start) + 3]
        script = ('record() { printf "%s %s\\n" "$1" "$2"; }\n'
                  'firewall-cmd() { echo "Authorization failed." >&2; return 253; }\n'
                  'ip() { return 1; }; grep() { return 1; }\n'
                  '_ssh_port=; _cfg_ssh_port=722; _csb_non_fedora=false; CSB_HOST=false\n'
                  + helper + source[start:end])
        run = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c', script], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn(' FAIL', run.stdout)
        self.assertNotIn(' PASS', run.stdout)
        self.assertIn('firewall-zone WARN', run.stdout)

    def test_unavailable_route_does_not_abort_other_smoke_checks(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('    _primary_iface=$(ip route')
        end = source.index('    unset _primary_iface', start)
        run = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c',
                              'ip() { return 1; }; zone=drop\n' + source[start:end] + 'echo continued'],
                             capture_output=True, text=True)
        self.assertEqual((run.returncode, run.stdout), (0, 'continued\n'))

    def test_native_power_baseline_does_not_require_tlp(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  # TLP is an explicit opt-in;')
        end = source.index('\n  # dconf system policies', start)
        with tempfile.TemporaryDirectory() as directory:
            # A native stack is active and TLP is absent. No hardware/service probes
            # should run at all when the managed TLP choice is disabled.
            executable = Path(directory) / 'systemctl'
            executable.write_text('#!/bin/sh\necho unexpected-power-probe >&2\nexit 1\n')
            executable.chmod(0o755)
            result = subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c',
                'record() { printf "%s %s\\n" "$1" "$2"; }; _tlp_enabled=false;\n' + source[start:end]],
                env=dict(os.environ, PATH=directory + ':' + os.environ['PATH']),
                capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), 'tlp-service SKIP')
            self.assertEqual(result.stderr, '')

    def test_vault_pass_stub_is_inspected_never_executed(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  _vp="$SCRIPT_DIR/vault-pass.sh"')
        end = source.index('\n  unset _vp', start)
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'executed'
            script = Path(directory) / 'vault-pass.sh'
            for body, expect in [("pass='CHANGE_ME'\n", 'WARN'), ('echo real\n', 'PASS')]:
                script.write_text('#!/bin/sh\ntouch %s\n%s' % (marker, body))
                script.chmod(0o700)
                result = subprocess.run(['bash', '-eu', '-c',
                    'record() { printf "%s %s\\n" "$1" "$2"; }; SCRIPT_DIR=' + directory + ';\n' + source[start:end]],
                    capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.startswith('vault-pass-stub ' + expect), result.stdout)
                self.assertFalse(marker.exists(), 'vault-pass.sh must not be executed')

    def test_old_shared_vault_helper_fails_naming_make_pull(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('    # An older helper hands age every enrolled YubiKey')
        end = source.index('    # shellcheck source=scripts/vault-path.sh', start)
        marker = '# laptop-setup shared vault helper (scripts/vault-shared.sh)\n'
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / 'vault-pass.sh'
            # the verdict is vault-shared.sh's full-text comparison (refresh-helper --check), not a grep for one line
            shared = Path(directory) / 'vault-shared.sh'
            for status, expect in [(1, 'FAIL'), (0, 'PASS')]:
                shared.write_text('#!/bin/sh\n[ "$*" = "refresh-helper --check" ] || exit 2\nexit %d\n' % status)
                shared.chmod(0o755)
                script.write_text('#!/bin/sh\n' + marker)
                result = subprocess.run(['bash', '-eu', '-c',
                    'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }; SCRIPT_DIR=' + directory + '; _vp=' + str(script) + ';\n' + source[start:end]],
                    capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.startswith('vault-helper-current ' + expect), result.stdout)
                if expect == 'FAIL':
                    # the first make pull after this change still runs the old recipe: the message names the script
                    self.assertIn('scripts/vault-shared.sh refresh-helper', result.stdout)

    def test_yubikey_check_passes_with_two_keys_plugged_in(self):
        # `ykman info` refuses to pick between two keys and exits non-zero: the check lists serials instead
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('if [[ -n $(exec_cmd ykman list --serials')
        end = source.index('\n\n', start)
        with tempfile.TemporaryDirectory() as directory:
            ykman = Path(directory) / 'ykman'
            for body, expect in [('[ "$1" = list ] && printf "10479606\\n36202585\\n" || exit 1', 'PASS'),
                                 ('exit 0', 'WARN')]:
                ykman.write_text('#!/bin/sh\n' + body + '\n')
                ykman.chmod(0o755)
                result = subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c',
                    'record() { printf "%s %s\\n" "$1" "$2"; }; exec_cmd() { "$@"; };\n' + source[start:end]],
                    env=dict(os.environ, PATH=directory + ':' + os.environ['PATH']), capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), 'yubikey ' + expect)

    def test_preflight_hmac_test_cues_only_a_key_with_slot_2_programmed(self):
        source = (ROOT / 'scripts/preflight.sh').read_text()
        start = source.index('      if ! command -v timeout &>/dev/null; then\n        record "yubikey_chalresp"')
        end = source.index('    else\n      record "yubikey_chalresp" "skip" "skipped in --json mode (interactive)"', start)
        shared = '#!/bin/sh\n# laptop-setup shared vault helper (scripts/vault-shared.sh)\n'
        cases = [  # (helper, programmed serials, status, serial asked)
            ('#!/bin/sh\necho pw\n', ['36202585'], 'pass', '36202585'),  # the old key has the lower serial
            ('#!/bin/sh\necho pw\n', [], 'warn', None),
            (shared, ['36202585'], 'skip', None)]
        for helper, programmed, status, asked in cases:
            with self.subTest(programmed=programmed, status=status), tempfile.TemporaryDirectory() as directory:
                d = Path(directory)
                (d / 'vault-pass.sh').write_text(helper)
                fake = d / 'bin/ykman'
                fake.parent.mkdir()
                fake.write_text('#!/bin/sh\n'
                    'if [ "$1" = list ]; then echo 10479606; echo 36202585; exit 0; fi\n'
                    'if [ "$3 $4" = "otp info" ]; then case "$2" in ' + ''.join(f'{x}) echo "Slot 2: programmed"; exit 0;; ' for x in programmed)
                    + '*) echo "Slot 2: empty"; exit 0;; esac; fi\n'
                    f'echo "$2" >> {d}/asked\nexit 0\n')
                fake.chmod(0o755)
                result = subprocess.run(['bash', '-eu', '-c',
                    'record() { printf "%s %s\\n" "$1" "$2"; }; JSON=false; SCRIPT_DIR=' + str(d) + ';\n'
                    'if true; then if true; then\n' + source[start:end] + '\nfi; fi'],
                    capture_output=True, text=True, env=dict(os.environ, PATH=f'{d}/bin:' + os.environ['PATH']))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.startswith('yubikey_chalresp ' + status), result.stdout)
                self.assertNotIn('10479606', result.stderr)  # the unrelated key is never named or cued
                self.assertEqual((d / 'asked').read_text().split() if (d / 'asked').exists() else [],
                                 [asked] if asked else [])

    def test_aide_monitor_match_needs_an_exact_entry(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        line = next(l for l in source.splitlines() if 'grep -qE "^${_path//./' in l)
        with tempfile.TemporaryDirectory() as directory:
            conf = Path(directory) / 'aide.conf'
            for text, expect in [('/etc/sysctl.d NORMAL\n', 0), ('/etc/sysctl.d$ NORMAL\n', 0),
                                 ('# /etc/sysctl.d NORMAL\n', 1), ('/etc/sysctl.dx NORMAL\n', 1),
                                 ('/etc/sysctlxd NORMAL\n', 1), ('/etc/sysctl.d.bak NORMAL\n', 1)]:
                conf.write_text(text)
                pattern = line.strip().split('if ', 1)[1].split(' /etc/aide.conf', 1)[0]
                result = subprocess.run(['bash', '-c', '_path=/etc/sysctl.d; ' + pattern + ' ' + str(conf)])
                self.assertEqual(result.returncode, expect, text)

    def test_home_tmp_probe_uses_a_binary_available_on_macos_and_linux(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('if [[ ! -d "$HOME/tmp" ]]')
        end = source.index('\nfi', start) + len('\nfi')
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / 'tmp').mkdir()
            tools = home / 'tools'
            tools.mkdir()
            copier = tools / 'cp'
            copier.write_text('#!/bin/sh\n[ "$1" = /bin/true ] && exit 1\nexec /bin/cp "$@"\n')  # /bin/cp: macOS has no /usr/bin/cp
            copier.chmod(0o755)
            result = subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c',
                                     'record() { printf "%s %s\\n" "$1" "$2"; };\n' + source[start:end]],
                                    env=dict(os.environ, HOME=str(home), PATH=str(tools) + ':' + os.environ['PATH']),
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), 'home-tmp-dir PASS')
            self.assertEqual(list((home / 'tmp').iterdir()), [])

    def test_scripts_with_a_missing_interpreter_are_named(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('_dead_scripts=""')
        end = source.index('unset _dead_scripts', start)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            scripts = home / '.local/bin'
            scripts.mkdir(parents=True)
            for name, body in [('ansible', '#!/gone/python3.13\n'), ('fine', '#!/bin/sh\n'), ('tab', '#!/bin/sh\t-e\n'),
                               ('elf', '\x7fELF\x00\x00#!/gone\n'), ('env', '#!/usr/bin/env python3\n')]:
                (scripts / name).write_text(body)
                (scripts / name).chmod(0o755)
            run = lambda: subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c',
                                          'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; };\n' + source[start:end]],
                                         env=dict(os.environ, HOME=str(home)), capture_output=True, text=True)
            result = run()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(result.stdout.startswith('local-bin-interpreters WARN'), result.stdout)
            self.assertIn('{ansible}', result.stdout)
            (scripts / 'ansible').unlink()
            self.assertEqual(run().stdout.strip(), 'local-bin-interpreters PASS')

    def test_intel_thermald_states_do_not_abort_diagnostics(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('    _thermald_state=')
        end = source.index('    unset _thermald_state', start) + len('    unset _thermald_state')
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / 'systemctl'
            executable.write_text('#!/bin/sh\nprintf "%s\\n" "$THERMAL_STATE"\nexit "$THERMAL_STATUS"\n')
            executable.chmod(0o755)
            for state, status, expected in [('not-found', '4', 'WARN'), ('masked', '1', 'WARN'),
                                            ('disabled', '1', 'PASS'), ('enabled', '0', 'PASS')]:
                with self.subTest(state=state):
                    result = subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c',
                                             'record() { printf "%s %s\\n" "$1" "$2"; };\n' + source[start:end]],
                                            env=dict(os.environ, PATH=directory + ':' + os.environ['PATH'],
                                                     THERMAL_STATE=state, THERMAL_STATUS=status),
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), 'thermald-unmasked-on-intel ' + expected)

    def test_chrony_query_failures_are_recorded_and_authenticated_sources_pass(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  if ! $CSB_HOST && command -v chronyc')
        end = source.index('  _chrony_svc=', start)
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / 'chronyc'
            executable.write_text('#!/bin/sh\n[ "$CHRONY_QUERY_FAIL" = 1 ] && exit 4\n'
                                  'case "$*" in\n  "-c sources") echo "^,*,time.example";;\n'
                                  '  "-c authdata") echo "time.example,NTS,1,15,256,135,0,0,8,100";;\nesac\n')
            executable.chmod(0o755)
            for fails, expected in [('0', 'PASS'), ('1', 'FAIL')]:
                result = subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c',
                                         'record() { printf "%s %s\\n" "$1" "$2"; }; CSB_HOST=false;\n' + source[start:end]],
                                        env=dict(os.environ, PATH=directory + ':' + os.environ['PATH'], CHRONY_QUERY_FAIL=fails),
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), 'chrony-nts-active ' + expected)
            denied = subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c',
                                     'record() { printf "%s %s\\n" "$1" "$2"; }; CSB_HOST=false; _chrony_auth_denied=true;\n'
                                     + source[start:end]],
                                    env=dict(os.environ, PATH=directory + ':' + os.environ['PATH'], CHRONY_QUERY_FAIL='0'),
                                    capture_output=True, text=True)
            self.assertEqual(denied.returncode, 0, denied.stderr)
            self.assertEqual(denied.stdout.strip(), 'chrony-nts-active WARN')

    def test_pam_record_parsing_preserves_posix_classes_and_keys(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            values = {'flk': 'deny=5\nunlock_time=900\nlocal_users_only\n',
                      'pwq': 'minlen=14\ndcredit=-1\nucredit=-1\nlcredit=-1\nocredit=-1\ndifok=4\nmaxrepeat=3\nenforce_for_root\n',
                      'pwh': 'remember=24\nenforce_for_root\n'}
            files = {'flk': 'faillock.conf', 'pwq': 'pwquality.conf', 'pwh': 'pwhistory.conf'}
            for suffix, content in values.items():
                fixture = root / files[suffix]
                fixture.write_text(content)
                start = source.index('  for _' + suffix + ' in \\\n')
                end = source.index('\n  done', start) + len('\n  done')
                loop = source[start:end].replace('/etc/security/' + files[suffix], str(fixture))
                for valid in [True, False]:
                    with self.subTest(suffix=suffix, valid=valid):
                        fixture.write_text(content if valid else '')
                        result = subprocess.run(['bash', '-c', 'record() { printf "%s %s\\n" "$1" "$2"; };\n'
                            '_flk_deny=5; _flk_unlock=900; _csb_non_fedora=false;\n' + loop],
                            capture_output=True, text=True)
                        self.assertEqual(result.returncode, 0, result.stderr)
                        rows = [line.split() for line in result.stdout.splitlines()]
                        self.assertTrue(rows)
                        self.assertTrue(all(key.startswith({'flk': 'faillock-', 'pwq': 'pwquality-', 'pwh': 'pwhistory-'}[suffix])
                                            and status == ('PASS' if valid else 'FAIL') for key, status in rows), rows)

    def test_faillock_thresholds_follow_config(self):
        """deny and unlock_time are what config.yml sets (the owner's 10 and 60), else group_vars' 5 and 900."""
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        reads = source[source.index('_flk_deny=$(_cfg_value'):]
        reads = reads[:reads.index('_flk_unlock=900\n') + len('_flk_unlock=900\n')]
        start = source.index('  for _flk in \\\n')
        end = source.index('\n  done', start) + len('\n  done')
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory) / 'faillock.conf'
            loop = source[start:end].replace('/etc/security/faillock.conf', str(fixture))
            cases = [  # config deny, config unlock, file content, expected deny and unlock status
                ('10', '60', 'deny = 10\nunlock_time = 60 # owner\nlocal_users_only\n', 'PASS', 'PASS'),
                ('10', '60', 'deny=5\nunlock_time=900\nlocal_users_only\n', 'FAIL', 'FAIL'),
                ('10', '60', 'deny=100\nunlock_time=600\nlocal_users_only\n', 'FAIL', 'FAIL'),
                ('', '', 'deny=5\nunlock_time=900\nlocal_users_only\n', 'PASS', 'PASS'),
                ('5|.*', '$(id)', 'deny=5\nunlock_time=900\nlocal_users_only\n', 'PASS', 'PASS'),
                ('5|.*', '$(id)', 'deny=7\nunlock_time=1\nlocal_users_only\n', 'FAIL', 'FAIL'),
            ]
            for deny, unlock, content, want_deny, want_unlock in cases:
                with self.subTest(deny=deny, unlock=unlock, content=content):
                    fixture.write_text(content)
                    result = subprocess.run(
                        ['bash', '-c', 'record() { printf "%s %s\\n" "$1" "$2"; };\n'
                         '_cfg_value() { case $1 in system_faillock_deny) printf %s "$D";; '
                         'system_faillock_unlock_time) printf %s "$U";; esac; }; _csb_non_fedora=false;\n'
                         + reads + loop],
                        env=dict(os.environ, D=deny, U=unlock), capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    rows = dict(line.split()[:2] for line in result.stdout.splitlines())
                    self.assertEqual((rows['faillock-deny'], rows['faillock-unlock-time'], rows['faillock-local-only']),
                                     (want_deny, want_unlock, 'PASS'), result.stdout)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux system checks')
    def test_system_only_keeps_json_clean_and_excludes_user_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            executable = home / 'authselect'
            executable.write_text('#!/bin/sh\necho "Current configuration is valid."\nexit 0\n')
            executable.chmod(0o755)
            chronyc = home / 'chronyc'
            chronyc.write_text('#!/bin/sh\nexit 4\n')
            chronyc.chmod(0o755)
            hostname = home / 'hostname'  # a real *.csb host would skip the chrony checks
            hostname.write_text('#!/bin/sh\necho fixture.example\n')
            hostname.chmod(0o755)
            result = subprocess.run(
                ['bash', '-E', '-c',
                 'trap \'printf "smoke command failed at line %s\\n" "$LINENO" >&2\' ERR; source "$1" "${@:2}"',
                 'smoke-fixture', str(ROOT / 'scripts/smoke-test.sh'), '--json', '--system-only', '--profile', 'personal'],
                env=dict(os.environ, HOME=str(home), PATH=str(home) + ':' + os.environ['PATH']),
                capture_output=True, text=True, timeout=60)
            self.assertIn(result.returncode, [0, 1], result.stderr)
            data = json.loads(result.stdout)
            names = {item['name'] for item in data['results']}
            self.assertIn('sysctl-ptrace-scope', names)
            self.assertNotIn('ssh-dir-perms', names)
            self.assertNotIn('home-dir-perms', names)
            self.assertEqual(next(item['status'] for item in data['results'] if item['name'] == 'chrony-nts-active'), 'FAIL')
            self.assertEqual(data['failures'], sum(item['status'] == 'FAIL' for item in data['results']))
            invalid = subprocess.run(
                ['bash', str(ROOT / 'scripts/smoke-test.sh'), '--system-only', '--user-only'],
                capture_output=True, text=True)
            self.assertEqual(invalid.returncode, 2)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux environment.d checks')
    def test_environment_export_opt_in_and_exact_managed_values(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            scripts = home / 'scripts'
            scripts.mkdir()
            shutil.copyfile(ROOT / 'scripts/smoke-test.sh', scripts / 'smoke-test.sh')
            binaries = home / 'bin'
            binaries.mkdir()
            for name in ['ssh', 'systemd-detect-virt']:
                executable = binaries / name
                executable.write_text('#!/bin/sh\nexit 1\n')
                executable.chmod(0o755)
            export = home / '.config/environment.d/containers.conf'
            export.parent.mkdir(parents=True)
            for enabled, content, expected in [
                (False, None, 'SKIP'), (True, None, 'FAIL'),
                (False, 'MY_SETTING=keep\n', 'SKIP'),
                (True, 'DOCKER_HOST=unix://${XDG_RUNTIME_DIR}/podman/podman.sock\nKIND_EXPERIMENTAL_PROVIDER=podman\n', 'PASS'),
                (True, 'NOT_DOCKER_HOST=remote\nNOT_KIND_EXPERIMENTAL_PROVIDER=podman\n', 'FAIL'),
            ]:
                with self.subTest(enabled=enabled, content=content):
                    (home / 'config.yml').write_text('containers_environment_d_enabled: ' + str(enabled).lower() + '\n')
                    if content is None:
                        export.unlink(missing_ok=True)
                    else:
                        export.write_text(content)
                    result = subprocess.run(
                        ['bash', str(scripts / 'smoke-test.sh'), '--json', '--user-only', '--profile', 'personal'],
                        env=dict(os.environ, HOME=str(home), PATH=str(binaries) + ':' + os.environ['PATH'],
                                 MOLECULE_PROJECT_DIRECTORY=str(ROOT)),
                        capture_output=True, text=True, timeout=60)
                    data = json.loads(result.stdout)
                    checks = {item['name']: item['status'] for item in data['results']}
                    self.assertEqual(checks['env-d-containers'], expected, data)

    def test_git_reads_seed_markers_profile_and_container_skips(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            binaries = home / 'bin'
            binaries.mkdir()
            for name, body in {
                'ssh': 'exit 255',
                'gcloud': 'echo "Google Cloud SDK 1.0.0"',
                'distrobox': 'shift 3\nexec "$@"',
            }.items():
                executable = binaries / name
                executable.write_text('#!/bin/sh\n' + body + '\n')
                executable.chmod(0o755)
            config = home / '.config/git/config'
            config.parent.mkdir(parents=True)
            config.write_text('# Ansible managed\n[core]\n fsmonitor = false\n hooksPath = ~/.config/git/template/hooks\n[safe]\n bareRepository = explicit\n')
            (home / '.vimrc').write_text('" Seeded by Ansible — safe to customize\n')
            ripgrep = home / '.config/ripgrep/config'
            ripgrep.parent.mkdir(parents=True)
            ripgrep.write_text('# Seeded by Ansible — safe to customize\n')
            env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home / '.config'),
                       PATH=str(binaries) + ':' + os.environ['PATH'],
                       GIT_CONFIG_NOSYSTEM='1', MOLECULE_PROJECT_DIRECTORY=str(ROOT))
            for name in list(env):
                if name.startswith('GIT_CONFIG_') and name != 'GIT_CONFIG_NOSYSTEM':
                    del env[name]
            for profile, mode in [('personal', 0o700), ('work', 0o550), ('personal', 0o770), ('personal', 0o755)]:
                with self.subTest(profile=profile, mode=oct(mode)):
                    home.chmod(mode)
                    result = subprocess.run(
                        ['bash', str(ROOT / 'scripts/smoke-test.sh'), '--json', '--user-only',
                         '--profile', profile, '--container', 'isolated-test'],
                        cwd=home, env=env, capture_output=True, text=True, timeout=60,
                    )
                    self.assertEqual(result.returncode, 1, result.stderr)  # incomplete fixture must fail
                    data = json.loads(result.stdout)
                    checks = {item['name']: item['status'] for item in data['results']}
                    for name in ['git-core.fsmonitor', 'git-safe.bareRepository', 'dotfile-.vimrc', 'dotfile-ripgreprc', 'git-hooks-path']:
                        self.assertEqual(checks[name], 'PASS', data)
                    for name in ['env-d-containers', 'env-d-ssh-agent'] if platform.system() == 'Linux' else []:
                        self.assertEqual(checks[name], 'SKIP', data)  # environment.d checks run only on Linux
                    if profile == 'personal':
                        self.assertEqual(checks['gitconfig-includeif'], 'SKIP', data)
                    # macOS: the system role that sets home permissions is Linux-only, so any mode passes
                    strict = platform.system() == 'Linux'
                    self.assertEqual(checks['home-dir-perms'], 'PASS' if mode in [0o700, 0o550] or not strict else 'FAIL', data)
                    home.chmod(0o700)
                    self.assertEqual(data['failures'], sum(status == 'FAIL' for status in checks.values()))


    def test_container_at_config_uses_the_configured_container_name(self):
        """make smoke-test-container passes @config: the container_name from config.yml, fedora-dev when unset or invalid."""
        for config, expected in [('container_name: my-box\n', 'my-box'), ('profile: work\n', 'fedora-dev'),
                                 ('container_name: "bad name; x"\n', 'fedora-dev')]:
            with self.subTest(config=config), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / 'scripts').mkdir()
                (root / 'scripts/smoke-test.sh').write_text((ROOT / 'scripts/smoke-test.sh').read_text())
                (root / 'config.yml').write_text(config)
                binaries = root / 'bin'
                binaries.mkdir()
                log = root / 'distrobox.log'
                fake = binaries / 'distrobox'
                fake.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> ' + shlex.quote(str(log)) + '\nexit 1\n')
                fake.chmod(0o755)
                env = dict(os.environ, HOME=str(root), PATH=str(binaries) + ':' + os.environ['PATH'])
                subprocess.run(['bash', str(root / 'scripts/smoke-test.sh'), '--json', '--user-only',
                                '--container', '@config'], cwd=root, env=env, capture_output=True, text=True, timeout=120)
                self.assertTrue(log.exists(), 'distrobox was never called')
                self.assertTrue(all(line.startswith('enter ' + expected + ' ') for line in log.read_text().splitlines()),
                                log.read_text()[:300])

    def test_gitconfig_check_fails_when_signing_key_file_is_missing(self):
        """dotfiles can enable commit signing before ssh_client deploys the key; verify must not PASS then."""
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('_gc="$HOME/.config/git/config"')
        end = source.index('if [[ -f "$HOME/.gitconfig" ]]', start)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            config = home / '.config/git/config'
            config.parent.mkdir(parents=True)
            config.write_text('# Ansible managed\n[user]\n\tsigningkey = ~/.ssh/id_ed25519_sk_signing.pub\n')

            def run():
                return subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c',
                    'record() { printf "%s %s\\n" "$1" "$2"; };\n' + source[start:end]],
                    env=dict(os.environ, HOME=str(home)), capture_output=True, text=True).stdout.strip()
            self.assertEqual(run(), 'dotfile-gitconfig FAIL')
            (home / '.ssh').mkdir()
            (home / '.ssh/id_ed25519_sk_signing.pub').write_text('key\n')
            self.assertEqual(run(), 'dotfile-gitconfig PASS')
            config.write_text('# Ansible managed\n[user]\n\tname = x\n')  # no signing configured: unaffected
            (home / '.ssh/id_ed25519_sk_signing.pub').unlink()
            self.assertEqual(run(), 'dotfile-gitconfig PASS')

    def test_acli_version_check_does_not_wait_on_a_locked_keyring(self):
        """acli blocks on the session bus while the login keyring is locked, even for --version. The tool loop must
        run it with the bus out of reach, so a locked keyring never hangs every gate and verify on the machine."""
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('for tool in "${_tools[@]}"; do')
        end = source.index('\ndone\n', start) + len('\ndone\n')
        with tempfile.TemporaryDirectory() as directory:
            acli = Path(directory) / 'acli'
            acli.write_text('#!/bin/sh\ncase "$DBUS_SESSION_BUS_ADDRESS" in\n  unix:path=/nonexistent*) echo 1.0 ;;\n'
                            '  *) sleep 30 ;;\nesac\n')
            acli.chmod(0o755)
            script = ('record() { printf "%s %s\\n" "$1" "$2"; }; exec_cmd() { "$@"; }; CONTAINER=""; _tool_absent=FAIL;\n'
                      '_tools=("acli:acli --version");\n' + source[start:end])
            env = dict(os.environ, PATH=f'{directory}:{os.environ["PATH"]}',
                       DBUS_SESSION_BUS_ADDRESS='unix:path=/run/user/1/bus')
            try:
                result = subprocess.run([BASH, '-c', script], env=env, capture_output=True, text=True, timeout=10)
            except subprocess.TimeoutExpired:
                self.fail('the acli version check waited on the session bus')
            self.assertEqual(result.stdout.strip(), 'acli PASS')

    def test_delegate_cron_check_wants_both_timers_not_just_a_working_help(self):
        """A stub that prints usage passes --help: the check must also see the tick and the watcher timer running (Linux: active,
        not just enabled; macOS: loaded, not just a plist on disk)."""
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# delegate-cron (docs/delegate-cron.md)')
        end = source.index('if [[ -d "$HOME/.claude-personal" ]]', start)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            tool = home / '.local/bin/delegate-cron'
            tool.parent.mkdir(parents=True)
            tool.write_text('#!/bin/sh\necho usage\n')
            tool.chmod(0o755)
            bin_dir = Path(directory) / 'bin'
            bin_dir.mkdir()
            enabled = Path(directory) / 'enabled'
            enabled.write_text('delegate-cron.timer\ndelegate-cron-watch.timer\n')
            systemctl = bin_dir / 'systemctl'  # answers by subcommand: is-enabled always 0, is-active 0 only for a listed UNIT (the last argument)
            systemctl.write_text(f'#!/bin/sh\n[ "$2" = is-active ] || exit 0\nfor unit; do :; done\ngrep -qx "$unit" {enabled}\n')
            systemctl.chmod(0o755)
            loaded = Path(directory) / 'loaded'  # LaunchAgent labels launchctl print finds; the file `gui` stands for a graphical login
            gui = Path(directory) / 'gui'
            launchctl = bin_dir / 'launchctl'
            launchctl.write_text(f'#!/bin/sh\n[ "$1" = print ] || exit 2\ncase "$2" in\n  */com.*) grep -qx "${{2##*/}}" {loaded} ;;\n'
                                 f'  *) [ -e {gui} ] ;;\nesac\n')
            launchctl.chmod(0o755)

            def run(**overrides):
                env = {'HOME': str(home), 'PATH': f'{bin_dir}:/usr/bin:/bin', 'CONTAINER': '', 'SYSTEM_ONLY': 'false',
                       'EUID': str(os.getuid())}
                env.update(overrides)
                return subprocess.run([BASH, '-c', 'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; };\n'
                                       '_cron_on=yes; IS_LINUX=${LINUX:-true};\n' + source[start:end]],
                                      env=env, capture_output=True, text=True, timeout=30).stdout.strip()
            self.assertEqual(run(), 'delegate-cron PASS')
            enabled.write_text('delegate-cron.timer\n')
            self.assertTrue(run().startswith('delegate-cron WARN'), 'the watcher timer is off')
            enabled.write_text('delegate-cron-watch.timer\n')
            self.assertTrue(run().startswith('delegate-cron WARN'), 'the tick timer is off')
            enabled.write_text('')  # enabled but stopped: is-enabled says 0, is-active says 3
            self.assertTrue(run().startswith('delegate-cron WARN'), 'both timers are stopped')
            # macOS: the two LaunchAgents stand in for the timers; the message names the LaunchAgent, not systemd
            agents = home / 'Library/LaunchAgents'
            agents.mkdir(parents=True)
            loaded.write_text('')
            self.assertTrue(run(LINUX='false').startswith('delegate-cron WARN'))
            gui.write_text('')  # a graphical login exists: a plist on disk that launchctl does not know is a job that is not loaded
            (agents / 'com.laptop-setup.delegate-cron.plist').write_text('x')
            (agents / 'com.laptop-setup.delegate-cron-watch.plist').write_text('x')
            result = run(LINUX='false')
            self.assertTrue(result.startswith('delegate-cron WARN'), result)
            self.assertIn('LaunchAgent com.laptop-setup.delegate-cron is not loaded', result)
            self.assertNotIn('timer', result)
            loaded.write_text('com.laptop-setup.delegate-cron\n')
            self.assertIn('delegate-cron-watch is not loaded', run(LINUX='false'))
            loaded.write_text('com.laptop-setup.delegate-cron-watch\n')
            self.assertTrue(run(LINUX='false').startswith('delegate-cron WARN'))
            loaded.write_text('com.laptop-setup.delegate-cron\ncom.laptop-setup.delegate-cron-watch\n')
            self.assertEqual(run(LINUX='false'), 'delegate-cron PASS')
            # no graphical login to load the plists: they load at the next one; without the plists it is still a WARN
            loaded.write_text('')
            gui.unlink()
            result = run(LINUX='false')
            self.assertTrue(result.startswith('delegate-cron PASS'), result)
            self.assertIn('loads at next login', result)
            (agents / 'com.laptop-setup.delegate-cron-watch.plist').unlink()
            self.assertTrue(run(LINUX='false').startswith('delegate-cron WARN'))
            launcher = home / '.local/share/laptop-setup/launchd'  # where the launcher's plists are
            launcher.mkdir(parents=True)
            (launcher / 'com.laptop-setup.delegate-cron-watch.plist').write_text('x')
            self.assertIn('loads at next login', run(LINUX='false'))

    def test_swarm_check_wants_the_ensure_job_running_when_ensure_is_on(self):
        """With agent_swarm_ensure_enabled, a working agent-swarm is not enough: the ensure timer (Linux, active) or LaunchAgent
        (macOS, loaded) must run, or standing agents are not restarted after a reboot. With ensure off it is not looked at."""
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# agent-swarm (docs/agent-swarm.md)')
        end = source.index('# delegate-cron (docs/delegate-cron.md)', start)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            tool = home / '.local/bin/agent-swarm'
            tool.parent.mkdir(parents=True)
            tool.write_text('#!/bin/sh\nexit 0\n')  # --help and validate both succeed
            tool.chmod(0o755)
            bin_dir = Path(directory) / 'bin'
            bin_dir.mkdir()
            active = Path(directory) / 'active'
            systemctl = bin_dir / 'systemctl'  # `systemctl --user is-active --quiet UNIT`: 0 only for a unit listed in the file
            systemctl.write_text(f'#!/bin/sh\nfor unit; do :; done\ngrep -qx "$unit" {active}\n')
            systemctl.chmod(0o755)
            loaded = Path(directory) / 'loaded'
            gui = Path(directory) / 'gui'
            launchctl = bin_dir / 'launchctl'  # `launchctl print DOMAIN/LABEL`: 0 only for a label listed in the file;
            launchctl.write_text(f'#!/bin/sh\ncase "$2" in */*/*) grep -qx "${{2##*/}}" {loaded};; *) [ -e {gui} ];; esac\n')  # print gui/UID: a login
            launchctl.chmod(0o755)
            active.write_text('')
            loaded.write_text('')
            gui.write_text('')

            def run(ensure='yes', linux='true'):
                env = {'HOME': str(home), 'PATH': f'{bin_dir}:/usr/bin:/bin', 'CONTAINER': '', 'SYSTEM_ONLY': 'false',
                       'EUID': str(os.getuid())}
                return subprocess.run([BASH, '-c', 'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; };\n'
                                       f'_swarm_on=yes; _swarm_ensure_on={ensure}; IS_LINUX={linux};\n' + source[start:end]],
                                      env=env, capture_output=True, text=True, timeout=30).stdout.strip()
            self.assertEqual(run(ensure='no'), 'agent-swarm PASS')
            result = run()
            self.assertTrue(result.startswith('agent-swarm WARN'), result)
            self.assertIn('agent-swarm-ensure.timer is not active', result)
            active.write_text('agent-swarm-ensure.timer\n')
            self.assertEqual(run(), 'agent-swarm PASS')
            # macOS: the LaunchAgent's label carries the GitHub user, so it is read from the plist's name
            result = run(linux='false')
            self.assertTrue(result.startswith('agent-swarm WARN'), result)
            self.assertIn('LaunchAgent is not loaded', result)
            self.assertNotIn('timer', result)
            gui.unlink()  # no login and no plist either: the job is missing, not waiting for a login
            self.assertTrue(run(linux='false').startswith('agent-swarm WARN'), 'no plist, no login')
            gui.write_text('')
            agents = home / '.local/share/laptop-setup/launchd'
            agents.mkdir(parents=True)
            (agents / 'com.example.claude-agent-swarm-ensure.plist').write_text('x')
            self.assertTrue(run(linux='false').startswith('agent-swarm WARN'), 'the plist is there but not loaded')
            gui.unlink()  # no graphical login: the apply left the job for the next one, as the delegate-cron check does
            result = run(linux='false')
            self.assertTrue(result.startswith('agent-swarm PASS'), result)
            self.assertIn('loads at next login', result)
            gui.write_text('')
            loaded.write_text('com.example.claude-agent-swarm-ensure\n')
            self.assertEqual(run(linux='false'), 'agent-swarm PASS')
            # a renamed GitHub user leaves a stale plist: a loaded one in any name counts, whatever the sort order
            for stale in ('com.aaa.claude-agent-swarm-ensure.plist', 'com.zzz.claude-agent-swarm-ensure.plist'):
                (agents / stale).write_text('x')
                self.assertEqual(run(linux='false'), 'agent-swarm PASS', stale)
                (agents / stale).unlink()

    def test_swarm_gh_token_check_reports_pending_and_loose_files(self):
        """No token file is pending (a PASS); a missing wrapper WARNs; a loose, empty or symlinked file or folder FAILs."""
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# swarm-gh-token (docs/agent-config.md)')
        end = source.index('# agent-swarm (docs/agent-swarm.md)', start)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            home.mkdir()
            tools = only_tools(Path(directory) / 'bin', 'stat')
            wrapper = home / '.local/bin/swarm-gh'
            swarm = home / '.config/laptop-setup/gh-review'
            token = swarm / 'gh-review-token'

            outputs = []

            def run(**overrides):
                env = {'HOME': str(home), 'PATH': str(tools), 'CONTAINER': '', 'SYSTEM_ONLY': 'false', 'EUID': str(os.getuid()),
                       'profile': 'work'}
                env.update(overrides)
                outputs.append(subprocess.run([BASH, '-c', 'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; };\n'
                                              '_swarm_gh_on=${SETTING:-$([[ "$profile" == work ]] && echo yes || echo no)};\n' + source[start:end]],
                                              env=env, capture_output=True, text=True, timeout=30).stdout.strip())
                return outputs[-1]
            self.assertTrue(run().startswith('swarm-gh-token WARN'))  # not deployed
            self.assertEqual(run(CONTAINER='dev'), '')  # a container run does not see the host's home
            wrapper.parent.mkdir(parents=True)
            wrapper.write_text('#!/bin/sh\n')
            wrapper.chmod(0o755)
            self.assertIn('swarm-gh-token PASS pending: no token in the vault', run())
            # off (the personal default, or an explicit false): a neutral PASS, with no hint to make a token
            self.assertEqual(run(profile='personal'), 'swarm-gh-token PASS not enabled on this profile (swarm_gh_token_enabled is off)')
            self.assertEqual(run(SETTING='no'), 'swarm-gh-token PASS not enabled on this profile (swarm_gh_token_enabled is off)')
            self.assertIn('pending: no token in the vault', run(profile='personal', SETTING='yes'))
            swarm.mkdir(parents=True)
            swarm.chmod(0o700)
            token.write_text('github_pat_EXAMPLE0123456789abcdefghij_KLMNOP\n')
            token.chmod(0o600)
            self.assertEqual(run(), 'swarm-gh-token PASS')
            for mode in (0o644, 0o640, 0o660):
                token.chmod(mode)
                self.assertTrue(run().startswith('swarm-gh-token FAIL'), oct(mode))
            token.chmod(0o600)
            swarm.chmod(0o755)
            self.assertTrue(run().startswith('swarm-gh-token FAIL'))
            swarm.chmod(0o700)
            token.write_text('')
            token.chmod(0o600)
            self.assertTrue(run().startswith('swarm-gh-token FAIL'))
            token.unlink()
            token.symlink_to(Path(directory) / 'elsewhere')
            self.assertTrue(run().startswith('swarm-gh-token FAIL'))
            moved = Path(directory) / 'moved-swarm'
            swarm.rename(moved)
            swarm.symlink_to(moved)
            self.assertTrue(run().startswith('swarm-gh-token FAIL'), 'a symlinked swarm folder')
            swarm.unlink()
            moved.rename(swarm)
            # the check never prints the token file, whichever state it is in (token.write_text above held a real-shaped one)
            token.unlink()
            token.write_text('github_pat_EXAMPLE0123456789abcdefghij_KLMNOP\n')
            token.chmod(0o644)
            run()
            self.assertGreaterEqual(len([line for line in outputs if 'FAIL' in line]), 5)
            self.assertNotIn('github_pat_', '\n'.join(outputs))

    def test_acli_auth_is_not_applicable_only_without_a_vault_token(self):
        """The marker acli.yml writes whenever the vault holds a token decides n/a vs WARN; a failed login WARNs."""
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# Jira through acli')
        end = source.index('unset _acli_site\n', start)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            bin_dir = only_tools(home / 'bin', 'grep')
            acli = home / 'bin/acli'

            def stub(name, body):
                (home / 'bin' / name).write_text('#!/bin/sh\n' + body + '\n')
                (home / 'bin' / name).chmod(0o755)
            stub('busctl', "echo 'a{sv} 1 \"Locked\" b false'")  # Linux: the login keyring is unlocked
            stub('security', 'exit 0')  # macOS: the login Keychain is unlocked

            def run(profile='work', site='redhat.atlassian.net', linux='true'):
                return subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c',
                    'record() { printf "%s %s\\n" "$1" "$2"; };\n' + source[start:end]],
                    env={'HOME': str(home), 'PATH': str(bin_dir), 'profile': profile, '_acli_site': site,
                         'CONTAINER': '', '_timeout_bin': '', 'IS_LINUX': linux},
                    capture_output=True, text=True).stdout.strip()
            self.assertEqual(run(), 'acli-auth PASS')  # no token ever, no acli: a work machine without Jira
            self.assertEqual(run(profile='personal'), 'acli-auth PASS')
            self.assertEqual(run(site=''), 'acli-auth PASS')
            marker = home / '.config/laptop-setup/acli-token-configured'
            marker.parent.mkdir(parents=True)
            marker.write_text('x\n')
            self.assertEqual(run(), 'acli-auth WARN')  # a token in the vault but no acli
            acli.write_text('#!/bin/sh\necho "unauthorized" >&2; exit 1\n')
            acli.chmod(0o755)
            self.assertEqual(run(), 'acli-auth WARN')  # a token, no digest, logged out: the failure shows
            self.assertEqual(run(linux='false'), 'acli-auth WARN')
            self.assertEqual(run(profile='personal'), 'acli-auth WARN')  # a personal opt-in is checked too
            stub('busctl', "echo 'a{sv} 1 \"Locked\" b true'")  # an SSH session: the keyring is locked, so status cannot tell
            self.assertEqual(run(), 'acli-auth SKIP')
            stub('security', 'exit 152')  # macOS over SSH: SecKeychainCopySettings fails on a locked Keychain
            self.assertEqual(run(linux='false'), 'acli-auth SKIP')
            (home / 'bin/busctl').unlink()  # an unknown probe result falls through to the status call
            self.assertEqual(run(), 'acli-auth WARN')
            stub('security', 'exit 127')
            self.assertEqual(run(linux='false'), 'acli-auth WARN')
            stub('busctl', "echo 'a{sv} 1 \"Locked\" b false'")
            stub('security', 'exit 0')
            acli.write_text('#!/bin/sh\necho "Site: redhat.atlassian.net"\n')
            self.assertEqual(run(), 'acli-auth PASS')

    def test_cross_session_inbound_check_fails_for_any_managed_dir_without_accept(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        parse = source[source.index('_cfg_read() { # mode key'):source.index('\nprofile="work"\n') + 1] + '_claude_extra_dirs=$(_cfg_list claude_extra_config_dirs)\n'
        start = source.index('_csi_bad=()')
        end = source.index('unset _cd _csi_bad _csi_seen', start)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            home.mkdir()
            config = Path(directory) / 'config.yml'
            config.write_text('')

            def run():
                return subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c',
                    'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; };\n' + parse
                    # the managed homes on a personal machine (smoke-test.sh sets _claude_dirs from profile)
                    + '_claude_dirs=("$HOME/.claude" "$HOME/.claude-work" "$HOME/.claude-per2")\n' + source[start:end]],
                    env=dict(os.environ, HOME=str(home), _cfg=str(config)), capture_output=True, text=True).stdout.strip()
            self.assertTrue(run().startswith('claude-cross-session-inbound FAIL no Claude config dir'))
            for name, value in [('.claude', 'accept'), ('.claude-per2', 'hold')]:
                (home / name).mkdir()
                (home / name / 'settings.json').write_text(json.dumps({'crossSessionInbound': value}))
            (home / '.claude-work').mkdir()  # no settings.json yet
            result = run()
            self.assertTrue(result.startswith('claude-cross-session-inbound FAIL'), result)
            self.assertIn('.claude-work .claude-per2', result)
            self.assertNotIn('.claude ', result.split(' of: ')[1])
            for name in ['.claude-work', '.claude-per2']:
                (home / name / 'settings.json').write_text(json.dumps({'crossSessionInbound': 'accept'}))
            self.assertEqual(run(), 'claude-cross-session-inbound PASS')
            # an unmanaged ~/.claude-* (not in claude_extra_config_dirs) is not checked
            (home / '.claude-tmp').mkdir()
            (home / '.claude-tmp' / 'settings.json').write_text(json.dumps({'crossSessionInbound': 'hold'}))
            self.assertEqual(run(), 'claude-cross-session-inbound PASS')
            (home / '.claude-second').mkdir()
            (home / '.claude-second' / 'settings.json').write_text(json.dumps({'crossSessionInbound': 'hold'}))
            self.assertEqual(run(), 'claude-cross-session-inbound PASS')
            for listing in (f'claude_extra_config_dirs: ["{home}/.claude-second"]  # a second login\n',
                            f"claude_extra_config_dirs:\n  - '{home}/.claude-second'\n  # comment\nprofile: work\n",
                            f'claude_extra_config_dirs: [{home}/.claude-third, {home}/.claude-second]\n'):
                with self.subTest(listing=listing):
                    config.write_text(listing)
                    result = run()
                    self.assertTrue(result.startswith('claude-cross-session-inbound FAIL'), result)
                    self.assertTrue(result.endswith('of: .claude-second — run: make apply CHUNK=agents'), result)
            (home / '.claude-second' / 'settings.json').write_text(json.dumps({'crossSessionInbound': 'accept'}))
            self.assertEqual(run(), 'claude-cross-session-inbound PASS')
            # only ~/.claude-<name> entries are read
            config.write_text(f'claude_extra_config_dirs: [{home}/.claude-tmp/../.claude-tmp, {directory}/.claude-tmp]\n')
            self.assertEqual(run(), 'claude-cross-session-inbound PASS')

    def test_agent_cli_logins_lists_each_logged_out_home_without_logging_in(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('_logged_out=()')
        end = source.index('unset _logged_out', start)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / 'home'
            tools = Path(directory) / 'tools'
            calls = Path(directory) / 'calls'
            home.mkdir()
            tools.mkdir()
            # Logged in: only ~/.claude, checked as cper runs it (CLAUDE_CONFIG_DIR set, token variables cleared),
            # plus the default (unset) login while $HOME/default-login exists (a separate Keychain item on macOS).
            (tools / 'claude').write_text(
                '#!/bin/sh\necho "claude $* ${CLAUDE_CONFIG_DIR-unset}" >> "$CALLS"\n'
                '[ "$1 $2" = "auth status" ] || exit 9\n[ -z "${ANTHROPIC_API_KEY+x}" ] || exit 0\n'
                '[ -z "${CLAUDE_CONFIG_DIR+x}" ] && { [ -e "$HOME/default-login" ]; exit; }\n'
                '[ "$CLAUDE_CONFIG_DIR" = "$HOME/.claude" ]\n')
            (home / 'default-login').touch()
            (tools / 'codex').write_text(
                '#!/bin/sh\necho "codex $* $CODEX_HOME" >> "$CALLS"\n[ "$1 $2" = "login status" ] || exit 9\n'
                '[ -n "${OPENAI_API_KEY+x}" ]\n')
            for tool in ('claude', 'codex'):
                (tools / tool).chmod(0o755)

            def run(prelude='', timeout_bin=''):
                result = subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c',
                    'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }; CONTAINER=; ONLY=; _codex_enabled=true; '
                    '_claude_home2_off=false; _timeout_bin=' + timeout_bin + '; ' + prelude + '\n' + source[start:end]],
                    env=dict(os.environ, HOME=str(home), CALLS=str(calls), CLAUDE_CONFIG_DIR='/elsewhere',
                             ANTHROPIC_API_KEY='x', OPENAI_API_KEY='x', PATH=str(tools) + ':' + os.environ['PATH']),
                    capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()

            self.assertEqual(run(), 'agent-cli-logins PASS')  # no managed homes yet
            (home / '.claude').mkdir()
            self.assertEqual(run(), 'agent-cli-logins PASS')
            (home / 'default-login').unlink()  # logged in only with CLAUDE_CONFIG_DIR set (the macOS split)
            self.assertEqual(run(), 'agent-cli-logins WARN not logged in, run: env -u CLAUDE_CONFIG_DIR claude auth login')
            (home / 'default-login').touch()
            for name in ('.claude-per2', '.codex-personal', '.claude-work'):  # .claude-work: Vertex, not checked
                (home / name).mkdir()
            expected = ('agent-cli-logins WARN not logged in, run: CLAUDE_CONFIG_DIR=~/.claude-per2 claude auth login; '
                        'CODEX_HOME=~/.codex-personal codex login')
            self.assertEqual(run(), expected)
            self.assertNotIn('\\~', run())
            self.assertEqual(run(timeout_bin=shutil.which('timeout') or ''), expected)
            self.assertNotIn('.claude-work', calls.read_text())
            self.assertTrue(all(' status ' in line for line in calls.read_text().splitlines()), calls.read_text())
            # config.yml homes, a disabled second instance, unselected or container runs
            (home / 'per').mkdir()
            self.assertEqual(run('_claude_home="~/per"; _claude_home2_off=true; _codex_enabled=false'),
                             'agent-cli-logins WARN not logged in, run: CLAUDE_CONFIG_DIR=~/per claude auth login')
            (Path(directory) / 'home2 x').mkdir()  # outside $HOME despite the shared prefix, with a space
            self.assertEqual(run('_claude_home="' + directory + '/home2 x"; _claude_home2_off=true; _codex_enabled=false'),
                             'agent-cli-logins WARN not logged in, run: CLAUDE_CONFIG_DIR=' + directory.replace('/', '/')
                             + '/home2\\ x claude auth login')
            # a hung status (timeout's 124) is not reported as a logout
            hang = Path(directory) / 'hang'
            hang.write_text('#!/bin/sh\nexit 124\n')
            hang.chmod(0o755)
            self.assertEqual(run('_claude_home2_off=true; _codex_enabled=false; _claude_home=~/nonexistent', str(hang)),
                             'agent-cli-logins PASS')
            self.assertEqual(run('_claude_home2_off=true; _codex_enabled=false', str(hang)),
                             'agent-cli-logins WARN login status timed out for: ~/.claude')
            # claude_extra_config_dirs: valid ~/.claude-<name> entries only, never the Vertex home
            (home / '.claude-extra').mkdir()
            extra = ('printf -v _claude_extra_dirs "%s\\n" "$HOME/.claude-extra" "$HOME/.claude-work" /tmp/x '
                     '"$HOME/.claude-Bad" "$HOME/.claude-per2"; _claude_home2="~/.claude-per2"; ')  # same home twice
            self.assertEqual(run(extra + '_claude_home2_off=true; _codex_enabled=false'),
                             'agent-cli-logins WARN not logged in, run: CLAUDE_CONFIG_DIR=~/.claude-extra claude auth login; '
                             'CLAUDE_CONFIG_DIR=~/.claude-per2 claude auth login')
            self.assertEqual(run(extra + '_codex_enabled=false'),
                             'agent-cli-logins WARN not logged in, run: CLAUDE_CONFIG_DIR=~/.claude-per2 claude auth login; '
                             'CLAUDE_CONFIG_DIR=~/.claude-extra claude auth login')
            calls.unlink()
            self.assertEqual(run('ONLY=,codex,'), '')
            self.assertFalse(calls.exists())
            self.assertEqual(run('CONTAINER=dev'), 'agent-cli-logins SKIP host-only')

    def test_machine_facts_and_personal2_homes(self):
        """Work: any personal2 home, .unused copy, symlink or launcher fails. Personal: each enabled home is there."""
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# Machine facts for runtime tools')
        end = source.index('  unset _mj\nfi\n', start) + len('  unset _mj\nfi\n')
        with tempfile.TemporaryDirectory() as home:
            h = Path(home)
            def run(prelude):
                result = subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c',
                    'record() { printf "%s %s\\n" "$1" "$2"; }; CONTAINER=; SYSTEM_ONLY=false; IS_LINUX=true; '
                    '_claude_home2_off=false; _codex_role=yes; _agy_role=yes; _codex_personal2=no; _agy_personal2=no; '
                    + prelude + '\n' + source[start:end]], env=dict(os.environ, HOME=home), capture_output=True,
                    text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip().splitlines()
            work = 'profile=work; _claude_home2_off=true'

            self.assertEqual(run(work), ['machine-facts WARN', 'personal2-homes PASS'])
            facts = h / '.local/share/laptop-setup'
            facts.mkdir(parents=True)
            # written by an older apply: no work floor for delegate
            (facts / 'machine.json').write_text('{\n  "profile": "work"\n}\n')
            self.assertEqual(run(work), ['machine-facts WARN', 'personal2-homes PASS'])
            # a retired work_delegation an older delegate still reads warns until the next apply drops it
            (facts / 'machine.json').write_text('{\n  "profile": "work",\n  "work_delegation": "personal",\n'
                                                '  "work_dirs": []\n}\n')
            self.assertEqual(run(work), ['machine-facts WARN', 'personal2-homes PASS'])
            (facts / 'machine.json').write_text('{\n  "profile": "work",\n  "work_dirs": []\n}\n')
            self.assertEqual(run(work), ['machine-facts PASS', 'personal2-homes PASS'])
            # every home and .unused copy fails on a work machine, a dangling symlink too
            for name in ['.claude-per2', '.codex-personal2', '.gemini-per2', '.claude-per2.unused',
                         '.codex-personal2.unused', '.gemini-per2.unused']:
                with self.subTest(name=name):
                    (h / name).mkdir()
                    self.assertEqual(run(work), ['machine-facts PASS', 'personal2-homes FAIL'])
                    (h / name).rmdir()
            (h / '.gemini-per2').symlink_to(h / 'nowhere')
            self.assertEqual(run(work), ['machine-facts PASS', 'personal2-homes FAIL'])
            (h / '.gemini-per2').unlink()
            # launchers: rendered in ~/.zshrc or defined by hand in local.zsh
            for path, text in [('.zshrc', 'oper2() (\n'), ('.zshrc', 'cper2() { _claude_personal x; }\n'),
                               ('.config/zsh/local.zsh', 'function gper2 () {\n'),
                               ('.config/zsh/local.zsh', "alias cper2='claude'\n")]:
                with self.subTest(path=path, text=text):
                    (h / path).parent.mkdir(parents=True, exist_ok=True)
                    (h / path).write_text('oper() (\n' + text)
                    self.assertEqual(run(work), ['machine-facts PASS', 'personal2-homes FAIL'])
                    (h / path).write_text('oper() (\ncper() { x; }\n')
                    self.assertEqual(run(work), ['machine-facts PASS', 'personal2-homes PASS'])
            # personal: each enabled account's home must be there, gper2's on macOS too (agy's file token store)
            (facts / 'machine.json').write_text('{"profile": "personal", "work_dirs": []}\n')
            personal = 'profile=personal; _codex_personal2=yes; _agy_personal2=yes'
            self.assertEqual(run(personal), ['machine-facts PASS', 'personal2-homes WARN'])
            for name in ['.claude-per2', '.codex-personal2']:
                (h / name).mkdir()
            self.assertEqual(run(personal), ['machine-facts PASS', 'personal2-homes WARN'])  # gper2 missing
            self.assertEqual(run(personal + '; IS_LINUX=false'), ['machine-facts PASS', 'personal2-homes WARN'])
            (h / '.gemini-per2').mkdir()
            self.assertEqual(run(personal), ['machine-facts PASS', 'personal2-homes PASS'])
            self.assertEqual(run(personal + '; IS_LINUX=false'), ['machine-facts PASS', 'personal2-homes PASS'])
            self.assertEqual(run(personal + '; IS_LINUX=false; _agy_personal2=no'),
                             ['machine-facts PASS', 'personal2-homes WARN'])  # a leftover home warns on macOS too
            # a home left behind with its account (or role) off warns, as agy-unused-homes did
            self.assertEqual(run(personal + '; _agy_personal2=no'), ['machine-facts PASS', 'personal2-homes WARN'])
            self.assertEqual(run(personal + '; _agy_role=no'), ['machine-facts PASS', 'personal2-homes WARN'])
            self.assertEqual(run(personal + '; _claude_home2_off=true'), ['machine-facts PASS', 'personal2-homes WARN'])
            self.assertEqual(run(work + '; CONTAINER=dev'), [])

    def test_agent_tmp_warns_on_size_full_tmp_and_missing_cleanup(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# Agent temp root on disk, aged by agent-tmp-clean')
        end = source.index('  unset _at _at_msg _at_kb _at_free_kb _at_use', start)
        end = source.index('fi\n', end) + 3
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            tools = only_tools(home / 'bin', 'cut', 'awk', 'sed', 'id')
            stubs = {'du': 'printf "%s\\t%s\\n" "$DU_KB" "$3"',
                     # -Pk: free KiB in column 4; -P: bytes used in column 5; -Pi: inodes used in column 5
                     'df': 'case "$1" in -Pk) u=1;; -Pi) u=$DF_INODE;; *) u=$DF_USE;; esac\n'
                           'printf "fs blocks used avail use mount\\nfs 1 1 %s %s%% /\\n" "$DF_FREE_KB" "$u"',
                     'systemctl': 'exit "$TIMER_RC"', 'launchctl': 'exit "$LAUNCH_RC"'}
            for name, body in stubs.items():
                (tools / name).write_text('#!/bin/sh\n' + body + '\n')
                (tools / name).chmod(0o755)

            def run(linux=True, uid0=False, container='', system_only='false', **env):
                values = dict(DU_KB='1024', DF_FREE_KB=str(500 * 1048576), DF_USE='35', DF_INODE='40', TIMER_RC='0',
                              LAUNCH_RC='0', ONLY='')
                values.update(env)
                prelude = (f'record() {{ printf "%s %s %s\\n" "$1" "$2" "${{3:-}}"; }}; IS_LINUX={str(linux).lower()}; '
                           f'CONTAINER={container}; SYSTEM_ONLY={system_only}; ' + ('FAKE_EUID=0; ' if uid0 else ''))
                result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c', prelude + '\n' + source[start:end].replace(
                                            '"$EUID"', '"${FAKE_EUID:-$EUID}"')],  # EUID is read-only
                                        env=dict(os.environ, HOME=directory, PATH=str(tools), **values),
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()

            self.assertIn('agent-tmp WARN ' + directory + '/tmp/t is missing', run())
            (home / 'tmp/t').mkdir(parents=True)
            self.assertIn('no tmpfiles rule', run())
            (home / '.config/user-tmpfiles.d').mkdir(parents=True)
            (home / '.config/user-tmpfiles.d/agent-tmp.conf').write_text('d x\n')
            self.assertEqual(run(), f'agent-tmp PASS {directory}/tmp/t: 1 MB')
            self.assertIn('holds 21 GB (over 20 GB)', run(DU_KB=str(21 * 1048576)))
            self.assertIn('over 10% of the 50 GB free', run(DU_KB=str(6 * 1048576), DF_FREE_KB=str(50 * 1048576)))
            self.assertEqual(run(DU_KB=str(4 * 1048576), DF_FREE_KB=str(50 * 1048576)).split()[1], 'PASS')
            self.assertIn('/tmp is 81% full', run(DF_USE='81'))
            self.assertEqual(run(DF_USE='80').split()[1], 'PASS')
            self.assertIn('/tmp has used 90% of its inodes', run(DF_INODE='90'))
            self.assertIn('agent-tmp-clean.timer is not active', run(TIMER_RC='3'))
            self.assertIn('agent-orphan-reap.timer is not active', run(TIMER_RC='3'))
            # only the owner can clear the size; anything beside it, or alone, is not theirs
            big = str(21 * 1048576)
            self.assertTrue(run(DU_KB=big).endswith('(over 20 GB) (owner step)'))
            self.assertTrue(run(DU_KB=str(6 * 1048576), DF_FREE_KB=str(50 * 1048576)).endswith(' (owner step)'))
            for output in (run(DU_KB=big, TIMER_RC='3'), run(TIMER_RC='3'), run(DF_USE='81')):
                self.assertNotIn('(owner step)', output)
            # macOS: the LaunchAgent instead of the timer; /tmp is on disk there
            self.assertEqual(run(linux=False, DF_USE='99', TIMER_RC='3').split()[1], 'PASS')
            self.assertIn('com.laptop-setup.agent-tmp-clean not loaded', run(linux=False, LAUNCH_RC='113'))
            self.assertEqual(run(uid0=True).split()[1], 'SKIP')
            self.assertEqual(run(container='dev'), '')
            self.assertEqual(run(system_only='true'), '')
            # --only leaves the size walk out unless it names agent-tmp
            self.assertEqual(run(ONLY=',other,'), '')
            self.assertEqual(run(ONLY=',agent-tmp,').split()[1], 'PASS')

    def test_shared_memory_warns_over_16_gb_and_names_the_biggest_qemu(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# Shared memory: tmpfs files and the memory of a qemu VM')
        end = source.index('  unset _sm_kb _sm_vm\nfi\n', start) + len('  unset _sm_kb _sm_vm\nfi\n')
        with tempfile.TemporaryDirectory() as directory:
            tools = only_tools(Path(directory) / 'bin', 'awk', 'sort', 'head')
            (tools / 'ps').write_text('#!/bin/sh\nprintf "%s\\n" "$PS_OUT"\n')
            (tools / 'ps').chmod(0o755)
            meminfo = Path(directory) / 'meminfo'

            def run(shmem_kb='66540', linux=True, container='', system_only='false', ps_out='', only=''):
                meminfo.write_text(f'MemTotal: 64000000 kB\nShmem: {shmem_kb} kB\n')
                prelude = (f'record() {{ printf "%s %s %s\\n" "$1" "$2" "${{3:-}}"; }}; IS_LINUX={str(linux).lower()}; '
                           f'CONTAINER={container}; SYSTEM_ONLY={system_only}; ONLY={only}; ')
                result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c', prelude + source[start:end]],
                                        env=dict(os.environ, PATH=str(tools), SMOKE_MEMINFO=str(meminfo), PS_OUT=ps_out),
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()

            self.assertEqual(run(), 'shared-memory PASS Shmem is 64 MB')
            self.assertEqual(run(str(16 * 1048576)).split()[1], 'PASS')  # exactly 16 GB is fine
            vms = ' 9000000  111 /usr/bin/qemu-system-x86_64 -cpu host -m 4G\n31000000 222 /usr/bin/qemu-system-x86_64 -m 32G -smp 8'
            warned = run(str(30 * 1048576), ps_out=vms)
            self.assertIn('shared-memory WARN Shmem is 30 GB', warned)
            self.assertIn('biggest VM: pid 222, 29 GB resident, -m 32G', warned)
            self.assertIn('no qemu process', run(str(30 * 1048576)))
            self.assertEqual(run('x').split()[1], 'SKIP')  # no number
            self.assertEqual(run(linux=False), '')
            self.assertEqual(run(container='dev'), '')
            self.assertEqual(run(system_only='true'), '')
            self.assertEqual(run(only=',other,'), '')

    def test_auto_apply_check_reports_setup_and_the_last_run(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# The opt-in unattended apply (roles/dotfiles/files/laptop-auto-apply.sh)')
        end = source.index('unset _auto_apply\n', start)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            tools = only_tools(home / 'bin', 'find', 'head', 'id')
            for name, rc in (('systemctl', 'TIMER_RC'), ('launchctl', 'LAUNCH_RC')):
                (tools / name).write_text(f'#!/bin/sh\nexit "${rc}"\n')
                (tools / name).chmod(0o755)
            base = home / '.config/laptop-setup/auto-apply'

            def run(enabled='yes', linux=True, uid0=False, **env):
                prelude = (f'record() {{ printf "%s %s %s\\n" "$1" "$2" "${{3:-}}"; }}; IS_LINUX={str(linux).lower()}; '
                           f'CONTAINER=; SYSTEM_ONLY=false; _auto_apply={enabled}; ' + ('FAKE_EUID=0; ' if uid0 else ''))
                result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c', prelude + '\n' + source[start:end].replace(
                                            '"$EUID"', '"${FAKE_EUID:-$EUID}"')],
                                        env=dict(os.environ, HOME=directory, PATH=str(tools), SUDO_USER='u',
                                                 **dict({'TIMER_RC': '0', 'LAUNCH_RC': '0'}, **env)),
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()

            self.assertEqual(run(enabled='no'), 'auto-apply PASS auto_apply_enabled is off')
            self.assertIn('auto-apply WARN the unattended apply is not set up', run())
            base.mkdir(parents=True)
            (base / 'auto-apply.conf').write_text('checkout=/x\n')
            (home / '.local/bin').mkdir(parents=True)
            (home / '.local/bin/laptop-auto-apply').write_text('#!/bin/sh\n')
            (home / '.local/bin/laptop-auto-apply').chmod(0o755)
            self.assertIn('not set up', run(TIMER_RC='1'))
            # macOS: the agent must be loaded, not just installed
            self.assertIn('not set up', run(linux=False, LAUNCH_RC='113'))
            self.assertEqual(run(linux=False), 'auto-apply PASS has not run yet')
            self.assertEqual(run(), 'auto-apply PASS has not run yet')
            # Runs that only skip leave no ok stamp: the job is doing nothing
            (base / 'status').write_text('skipped 2026-12-10T00:00:00Z abc checkout is on feature, not main\n')
            self.assertIn('auto-apply WARN no ok run yet: skipped', run())
            (base / 'last-ok').write_text('')
            self.assertEqual(run(), 'auto-apply PASS')
            stale = time.time() - 3 * 86400
            os.utime(base / 'last-ok', (stale, stale))
            self.assertIn('auto-apply WARN no ok run in two days: skipped', run())
            (base / 'last-ok').write_text('')
            (base / 'status').write_text('ok 2026-12-10T00:00:00Z abc applied: dotfiles\n')
            self.assertEqual(run(), 'auto-apply PASS')
            (base / 'status').write_text('failed 2026-12-10T00:00:00Z abc apply failed: dotfiles\n')
            self.assertIn('auto-apply FAIL failed 2026-12-10', run())
            (base / 'status').write_text('error 2026-12-10T00:00:00Z abc make pull failed\n')
            self.assertIn('auto-apply FAIL error', run())
            self.assertEqual(run(LAPTOP_AUTO_APPLY_RUNNING='1'), 'auto-apply PASS checked from within its own run')
            self.assertEqual(run(uid0=True).split()[1], 'SKIP')
            old = time.time() - 3 * 86400
            os.utime(base / 'status', (old, old))
            self.assertIn('auto-apply WARN no run in two days: error', run())

    def test_macos_remote_access_needs_the_key_policy_and_mosh_firewall_rule(self):
        """Remote Login never counts as fine without the key-only policy; it waits for authorized_keys."""
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  _missing="" _rl_wait=false')
        end = source.index('  unset _missing _rl_wait _rl_on _mosh _alf _alf_apps _sshd_policy', start)
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory).resolve()
            only_tools(d / 'bin', 'sed', 'cat', 'awk', 'sort', 'realpath', 'grep')
            (d / 'home/.ssh').mkdir(parents=True)
            (d / 'prefix/bin').mkdir(parents=True)
            mosh = d / 'prefix/bin/mosh-server'
            mosh.write_text('')
            for name, body in [('launchctl', '[ -e "$STATE/$(echo "$2" | sed s,system/,,)" ]'),
                               ('brew', 'echo "$PREFIX"'), ('alf', 'cat "$STATE/apps" 2>/dev/null')]:
                (d / 'bin' / name).write_text('#!/bin/sh\n' + body + '\n')
                (d / 'bin' / name).chmod(0o755)
            state = d / 'state'
            (state / 'sshd_config.d').mkdir(parents=True)
            policy = state / 'sshd_config.d/000-laptop-setup.conf'
            (state / 'sshd_config').write_text('Include /etc/ssh/sshd_config.d/*\n')  # not this directory
            hostkey, plist, templates = state / 'ssh_host_ecdsa_key.pub', state / 'sshd.plist', d / 'templates'
            for kind in ('rsa', 'ecdsa', 'ed25519'):
                (state / f'ssh_host_{kind}_key.pub').write_text(f'ssh-{kind} AAAA root@host\n')
            templates.mkdir()  # empty until the template content checks below
            helper_start = source.index('_tpl_static_lines_in() {')
            helper = source[helper_start:source.index('\n}\n', helper_start) + 3]

            def run(remote_login, screen_sharing=False, molecule=''):
                result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c',
                    'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; };' + helper +
                    f' _macos_remote_login={remote_login} _macos_screen_sharing={screen_sharing};'
                    f' _alf={d}/bin/alf _sshd_policy={policy} _sshd_config={state}/sshd_config;'
                    f' _sshd_hostkeys={state}/ssh_host _sshd_plist={plist} _tpl_dir={templates};\n' + source[start:end]],
                    env=dict(os.environ, PATH=f'{d}/bin', HOME=str(d / 'home'),
                             STATE=str(state), PREFIX=str(d / 'prefix'), MOLECULE_PROJECT_DIRECTORY=molecule),
                    capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()
            self.assertTrue(run('false').startswith('macos-remote-access PASS remote access not managed'))
            (state / 'apps').write_text(f'1 : {mosh} \n')
            self.assertTrue(run('true').startswith('macos-remote-access WARN sshd stays off'))
            (state / 'apps').write_text('')
            self.assertIn('mosh-server-firewall', run('true'))
            (state / 'apps').write_text(f'1 : {mosh} \n')
            (d / 'home/.ssh/authorized_keys').write_text('sk-ssh-ed25519@openssh.com AAAA k\n')
            self.assertEqual(run('true'), 'macos-remote-access FAIL missing: sshd — run: make apply CHUNK=desktop (needs sudo)')
            (state / 'com.openssh.sshd').write_text('')  # Remote Login on from System Settings, without the policy
            self.assertTrue(run('false').startswith('macos-remote-access FAIL missing: sshd-key-policy'))
            # GitHub's macOS runners have Remote Login on: a WARN under Molecule, but only when that is all
            self.assertTrue(run('false', molecule='/src').startswith('macos-remote-access WARN Remote Login on'))
            self.assertTrue(run('false', 'true', molecule='/src').startswith('macos-remote-access FAIL'))
            self.assertIn('sshd', run('true'))  # and not our job on ssh_port
            (state / 'com.openssh.sshd').unlink()
            (state / 'com.laptop-setup.sshd').write_text('')
            self.assertIn('sshd-key-policy', run('true'))
            policy.write_text('# PasswordAuthentication no\n')
            self.assertIn('sshd-key-policy(PasswordAuthentication-no)', run('true'))
            policy.write_text('PasswordAuthentication no\nKbdInteractiveAuthentication no\n')
            self.assertIn('sshd-key-policy(not-included-by-sshd_config)', run('true'))
            (state / 'sshd_config').write_text(f'Include {state}/sshd_config.d/*\nAuthorizedKeysFile .ssh/authorized_keys\n')
            self.assertEqual(run('true'), 'macos-remote-access PASS')
            (state / 'sshd_config').write_text('Include sshd_config.d/*\nPasswordAuthentication yes\n')  # relative; after ours
            self.assertEqual(run('true'), 'macos-remote-access PASS')
            (state / 'sshd_config').write_text(f'kbdinteractiveauthentication=yes\nInclude {state}/sshd_config.d/*\n')
            self.assertIn('sshd-password-auth(sshd_config)', run('true'))
            (state / 'sshd_config').write_text(f'Include {state}/sshd_config.d/*\n')
            (state / 'sshd_config.d/100-macos.conf').write_text('PasswordAuthentication yes\n')  # sorts after ours
            (state / 'sshd_config.d/.hidden.conf').write_text('PasswordAuthentication yes\n')  # sshd's * skips it
            self.assertEqual(run('true'), 'macos-remote-access PASS')
            (state / 'sshd_config.d/000-early.conf').write_text('UsePAM yes\n')  # C order: 000-e before 000-l
            result = run('true')
            self.assertIn('sshd-key-policy-first(000-early.conf sorts before it)', result)
            self.assertNotIn('sshd-password-auth', result)
            (state / 'sshd_config.d/000-early.conf').write_text('  ChallengeResponseAuthentication yes\n')
            self.assertIn('sshd-password-auth(000-early.conf)', run('true'))
            (state / 'sshd_config.d/000-early.conf').unlink()
            self.assertEqual(run('true'), 'macos-remote-access PASS')
            self.assertIn('Screen-Sharing', run('true', 'true'))
            # what the sshd block writes as root (owner-todo reads these): host keys, then each file holding every
            # line of its template that has no Jinja
            hostkey.unlink()  # any one type missing: ssh-keygen -A would make it
            self.assertIn('missing: sshd-host-keys', run('true'))
            hostkey.write_text('ecdsa-sha2-nistp256 AAAA root@host\n')
            (templates / 'sshd-macos.conf.j2').write_text(
                '{# note #}\n{% set a = x | default({\n  1: 2}) %}\nPasswordAuthentication no\n'
                'MaxSessions {{ n }}\n{% if t %}\nUnusedConnectionTimeout {{ t }}\n{% endif %}\n'
                'Banner {{ b |\n  default(c) }}\nCompression no\n')
            (templates / 'sshd-launchd.plist.j2').write_text('<!-- {{ ansible_managed }} -->\n  <key>Label</key>\n')
            policy.write_text('PasswordAuthentication no\nMaxSessions 4\n')
            self.assertIn('000-laptop-setup.conf(outdated)', run('true'))
            policy.write_text('PasswordAuthentication no\nMaxSessions 4\nCompression no   \n')
            self.assertEqual(run('true'), 'macos-remote-access FAIL missing: sshd.plist — run: make apply CHUNK=desktop (needs sudo)')
            plist.write_text('<!-- managed -->\n  <key>Program</key>\n')
            self.assertIn('sshd.plist(outdated)', run('true'))
            plist.write_text('<!-- managed -->\n  <key>Label</key>\n')
            self.assertEqual(run('true'), 'macos-remote-access PASS')
            # earlier Homebrew mosh versions left in the firewall: the role removes them
            (state / 'apps').write_text(f'1 : {mosh} \n2 : /opt/homebrew/Cellar/mosh/1.4.0_1/bin/mosh-server \n')
            self.assertIn('stale-mosh-server-firewall-entries', run('true'))
            mosh.unlink()  # the role removes them even with mosh itself gone
            (state / 'apps').write_text('2 : /opt/homebrew/Cellar/mosh/1.4.0_1/bin/mosh-server \n')
            self.assertIn('stale-mosh-server-firewall-entries', run('true'))

    def test_macos_screen_desktop_macs_stay_on_and_unlocked(self):
        """A desktop model (or desktop_macos_stay_unlocked: yes) expects no screen saver, display or system sleep."""
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  # Screen as the Linux idle settings')
        end = source.index('  unset _unlocked _model', start)
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory).resolve()
            only_tools(d / 'bin', 'sed', 'awk', 'head', 'cat')
            for name, body in [('system_profiler', 'cat "$STATE/model" 2>/dev/null'),  # no file: the probe fails
                               ('defaults', 'cat "$STATE/idle"'),
                               ('pmset', 'printf "AC Power:\\n displaysleep %s\\n sleep %s\\n" "$(cat "$STATE/ds")" "$(cat "$STATE/sl")"'),
                               ('sysadminctl', 'echo "2026-12-01 sysadminctl[1:2] $(cat "$STATE/lock")" >&2')]:
                (d / 'bin' / name).write_text('#!/bin/sh\n' + body + '\n')
                (d / 'bin' / name).chmod(0o755)
            state = d / 'state'
            state.mkdir()

            # sysadminctl -screenLock status prints one of: screenLock is off, screenLock delay is immediate,
            # screenLock delay is N seconds (strings in /usr/sbin/sysadminctl)
            def run(setting, model, idle, ds, sl, lock='screenLock delay is 3600 seconds', always_on='false'):
                (state / 'model').unlink(missing_ok=True)
                if model is not None:
                    (state / 'model').write_text(f'Hardware:\n\n      Model Name: {model}\n' if model else '')
                for name, value in [('idle', idle), ('ds', ds), ('sl', sl), ('lock', lock)]:
                    (state / name).write_text(str(value))
                result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c',
                    'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; };'
                    f' _macos_stay_unlocked={setting} _macos_always_on={always_on} _idle_lock=3600 _idle_display=3900;'
                    " _macos_desktop_models=$'Mac mini\\nMac Studio\\nMac Pro\\niMac\\niMac Pro';\n" + source[start:end]],
                    env=dict(os.environ, PATH=f'{d}/bin', STATE=str(state)), capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return [line.rstrip() for line in result.stdout.strip().splitlines()]
            laptop = ('3600', '65', '1')
            desktop = ('0', '0', '0')
            # The fallback model list is the role's default
            fallback = re.search(r"_macos_desktop_models=\$'([^']*)'", source).group(1).split('\\n')
            role = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())
            self.assertEqual(fallback, role['desktop_macos_desktop_models'])
            self.assertEqual(re.search(r'_cfg_yes_no desktop_macos_stay_unlocked (\w+)', source).group(1),
                             role['desktop_macos_stay_unlocked'])
            self.assertEqual(run('auto', 'MacBook Pro', *laptop)[0], 'macos-screen PASS')
            self.assertEqual(run('auto', 'Mac mini', *desktop)[0], 'macos-screen PASS')
            self.assertEqual(run('auto', '', *laptop)[0], 'macos-screen PASS')  # no model name: a laptop
            self.assertEqual(run('auto', None, *laptop)[0], 'macos-screen PASS')  # system_profiler failed: a laptop
            self.assertEqual(run('yes', 'MacBook Air', *desktop)[0], 'macos-screen PASS')
            self.assertEqual(run('no', 'Mac Studio', *laptop)[0], 'macos-screen PASS')
            self.assertIn('not 0', run('auto', 'Mac mini', *laptop)[0])
            self.assertIn('display sleeps after 65 min, not 0', run('auto', 'iMac', '0', '65', '0')[0])
            self.assertIn('desktop Mac sleeps after 1 min', run('auto', 'Mac Pro', '0', '0', '1')[0])
            self.assertIn('not 3600', run('auto', 'MacBook Pro', *desktop)[0])
            # sleep 0 left behind once a Mac is no longer a desktop (make apply never restores it), unless always-on
            self.assertIn('undo: sudo pmset -c sleep 65', run('no', 'Mac mini', '3600', '65', '0')[0])
            self.assertEqual(run('auto', 'MacBook Pro', '3600', '65', '0', always_on='true')[0], 'macos-screen PASS')
            self.assertIn('sysadminctl -screenLock off', run('auto', 'Mac mini', *desktop)[1])
            self.assertTrue(run('auto', 'Mac mini', *desktop, lock='screenLock is off')[1].startswith('macos-screen-lock PASS'))
            self.assertIn('sysadminctl -screenLock off',
                          run('auto', 'Mac mini', *desktop, lock='screenLock delay is immediate')[1])
            self.assertIn('-screenLock immediate', run('auto', 'MacBook Pro', *laptop)[1])
            self.assertIn('-screenLock immediate', run('auto', 'MacBook Pro', *laptop, lock='screenLock is off')[1])
            self.assertEqual(run('auto', 'MacBook Pro', *laptop, lock='screenLock delay is immediate')[1],
                             'macos-screen-lock PASS')

    def test_macos_dev_tools_needs_every_tool(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  _brew=$( (brew --prefix)')
        end = source.index('  unset _brew _missing _t', start)
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            (d / 'bin').mkdir()
            (d / 'bin/brew').write_text('#!/bin/sh\necho "$PREFIX"\n')
            (d / 'bin/brew').chmod(0o755)
            prefix = d / 'prefix'

            def tool(path):
                path = prefix / path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('#!/bin/sh\n')
                path.chmod(0o755)
                return path

            def run():
                result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c',
                    'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }; _macos_python=python@3.14;\n'
                    + source[start:end]],
                    env=dict(os.environ, PATH=f'{d}/bin', PREFIX=str(prefix)),
                    capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()
            self.assertEqual(run(), 'macos-dev-tools FAIL missing: python(python@3.14) autoreconf automake glibtoolize '
                                    'pkg-config make(GNU) — run: make apply CHUNK=packages NOSUDO=1')
            for path in ['opt/python@3.14/libexec/bin/python', 'bin/autoreconf', 'bin/automake', 'bin/glibtoolize',
                         'bin/pkg-config']:
                tool(path)
            make = tool('opt/make/libexec/gnubin/make')
            self.assertEqual(run(), 'macos-dev-tools PASS')
            make.chmod(0o644)  # present but not executable
            self.assertEqual(run(), 'macos-dev-tools FAIL missing: make(GNU) — run: make apply CHUNK=packages NOSUDO=1')

    def test_docker_shim_needs_a_runnable_target(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  if ! $_podman_machine; then record "docker-shim"')
        end = source.index('  # Root in the machine logged in to each vault registry', start)
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            only_tools(d / 'bin', 'grep', 'sed')  # no host docker: /usr/bin/docker would take the PASS branch
            (d / 'home/.local/bin').mkdir(parents=True)
            shim = d / 'home/.local/bin/docker'
            podman = d / 'podman'

            def run(machine='true', docker_shim='true', molecule=''):
                result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c',
                    'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; };'
                    f' _podman_machine={machine} _docker_shim={docker_shim};\n' + source[start:end]],
                    env=dict(os.environ, PATH=f'{d}/bin', HOME=str(d / 'home'),
                             MOLECULE_PROJECT_DIRECTORY=molecule),
                    capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()
            self.assertEqual(run(machine='false'), 'docker-shim PASS containers_macos_machine_enabled is off')
            self.assertEqual(run(docker_shim='false'), 'docker-shim PASS containers_macos_docker_shim is off')
            self.assertTrue(run().startswith('docker-shim FAIL no docker command'))
            self.assertTrue(run(molecule='/src').startswith('docker-shim WARN no docker command'))
            # the shim as the containers role writes it
            task = next(t for t in yaml.safe_load((ROOT / 'roles/containers/tasks/macos-docker.yml').read_text())
                        if t.get('name') == 'Deploy the docker-to-podman shim (macOS)')
            shim.write_text(task['ansible.builtin.copy']['content'].replace('{{ containers_podman_bin }}', str(podman)))
            shim.chmod(0o755)
            self.assertEqual(run(), f'docker-shim FAIL the docker shim runs {podman}, which is not executable — '
                                    'run: make apply CHUNK=packages, then make apply CHUNK=containers')
            podman.write_text('#!/bin/sh\n')
            podman.chmod(0o755)
            self.assertEqual(run(), 'docker-shim PASS')
            shim.unlink()
            (d / 'bin/docker').write_text('#!/bin/sh\n')  # a real docker on PATH
            (d / 'bin/docker').chmod(0o755)
            self.assertEqual(run(), 'docker-shim PASS')
    @unittest.skipUnless(shutil.which('zsh'), 'zsh required')
    def test_macos_launchd_path_matches_what_zshenv_builds(self):
        """GUI apps get launchd's PATH: it must equal the PATH a bare zsh -c builds from ~/.zshenv."""
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index("  # GUI apps and launchd jobs get launchd's PATH")
        end = source.index('  unset _want _have', start)
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory).resolve()
            home, stubs = d / 'home', d / 'bin'
            home.mkdir()
            (home / '.zshenv').write_text('path=(/opt/brew/opt/coreutils/libexec/gnubin /opt/brew/bin $path); export PATH\n')
            only_tools(stubs, 'env', 'grep')  # env -i then finds the host zsh on the bare system PATH
            (stubs / 'launchctl').write_text('#!/bin/sh\n[ "$1 $2" = "getenv PATH" ] && [ -n "$LPATH" ] && echo "$LPATH"\n')
            (stubs / 'launchctl').chmod(0o755)

            def run(launchd_path, gnu='true'):
                result = subprocess.run([BASH, '-euo', 'pipefail', '-c',
                    f'record() {{ printf "%s %s\\n" "$1" "$2"; }}; _launchd_gnu={gnu};\n' + source[start:end]],
                    env={'PATH': str(stubs), 'HOME': str(home), 'LPATH': launchd_path}, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()
            if not shutil.which('zsh', path='/usr/bin:/bin:/usr/sbin:/sbin'):
                self.skipTest('no zsh on the system PATH')
            full = '/opt/brew/opt/coreutils/libexec/gnubin:/opt/brew/bin:/usr/bin:/bin:/usr/sbin:/sbin'
            self.assertEqual(run(full), 'macos-launchd-path PASS')
            self.assertEqual(run('/usr/bin:/bin:/usr/sbin:/sbin'), 'macos-launchd-path FAIL')  # launchd's default
            self.assertEqual(run(''), 'macos-launchd-path FAIL')
            # dotfiles_macos_launchd_gnu_tools: false: GUI apps get the PATH without the GNU tools first
            self.assertEqual(run('/opt/brew/bin:/usr/bin:/bin:/usr/sbin:/sbin', gnu='false'), 'macos-launchd-path PASS')
            self.assertEqual(run(full, gnu='false'), 'macos-launchd-path FAIL')

    def test_macos_launcher_jobs_names_the_unloaded_ones(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index("  # The launcher's failure at login is silent")
        end = source.index('  unset _dir _unloaded', start)
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory).resolve()
            jobs, stubs = d / 'jobs', d / 'bin'
            jobs.mkdir()
            only_tools(stubs, 'id')
            # "on" is loaded in gui/, "bg" in user/, "off" is disabled, "lost" is none of these
            (stubs / 'launchctl').write_text(
                '#!/bin/sh\ncase "$1 $2" in\n'
                '  print-disabled*) printf \'\\t"off" => disabled\\n\' ;;\n'
                '  "print gui/"*/on|"print user/"*/bg) ;;\n'
                '  *) exit 113 ;;\nesac\n')
            (stubs / 'launchctl').chmod(0o755)

            def run():
                result = subprocess.run([BASH, '-euo', 'pipefail', '-c',
                    f'record() {{ printf "%s %s %s\\n" "$1" "$2" "${{3:-}}"; }}; _dir={jobs};\n' + source[start:end]],
                    env={'PATH': str(stubs)}, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.splitlines()
            self.assertEqual(run(), ['macos-launcher-jobs PASS '])
            for label in ('on', 'bg', 'off', 'lost'):
                (jobs / f'{label}.plist').write_text('')
            lines = run()
            self.assertEqual(len(lines), 1, lines)
            self.assertTrue(lines[0].startswith('macos-launcher-jobs WARN lost is not loaded'), lines)

    def test_macos_zshenv_path_and_launchd_agent_socket(self):
        """Bare-PATH zsh (ssh remote commands) must get Homebrew and GNU tools first; launchd must name the agent."""
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  _zpath=$(env -i')
        end = source.index('  unset _brew _zpath _missing _sock', start)
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory).resolve()
            home, brew, stubs = d / 'home', d / 'brew', d / 'bin'
            for path in (home, brew / 'bin', brew / 'opt/coreutils/libexec/gnubin'):
                path.mkdir(parents=True)
            only_tools(stubs, 'env')  # env -i then finds the host zsh on the bare system PATH
            (stubs / 'launchctl').write_text('#!/bin/sh\n[ "$1 $2" = "getenv SSH_AUTH_SOCK" ] && [ -n "$SOCK" ] && echo "$SOCK"\n')
            (stubs / 'launchctl').chmod(0o755)
            # ssh-add -l: 0 keys listed, 1 an agent with no keys, 2 no agent on the socket (also when asked about another one)
            (stubs / 'ssh-add').write_text('#!/bin/sh\n[ "$SSH_AUTH_SOCK" = "$HOME/.ssh/ssh-agent.socket" ] || exit 2\n'
                                           'exit "$AGENT_RC"\n')
            (stubs / 'ssh-add').chmod(0o755)

            # timeout 10 cmd...: runs cmd, or stands for an agent that never answers (exit 124)
            (stubs / 'timeout').write_text('#!/bin/sh\n[ -n "$HANG" ] && exit 124\nshift\nexec "$@"\n')
            (stubs / 'timeout').chmod(0o755)

            def run(zshenv, sock, gnu='true', molecule='', agent='1', hang=''):
                (home / '.zshenv').write_text(zshenv)
                result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c',
                    'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; };'
                    f' _brew={brew} _macos_gnu_tools={gnu} _timeout_bin={stubs}/timeout;\n' + source[start:end]],
                    env=dict(os.environ, PATH=str(stubs), HOME=str(home), SOCK=sock, AGENT_RC=agent, HANG=hang,
                             MOLECULE_PROJECT_DIRECTORY=molecule), capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.splitlines()
            good = f'path=({home}/.local/bin {brew}/opt/coreutils/libexec/gnubin {brew}/bin $path)\n'
            sock = f'{home}/.ssh/ssh-agent.socket'
            self.assertEqual(run(good, sock), ['macos-zshenv-path PASS ', 'macos-launchd-ssh-auth-sock PASS '])
            late = f'path=({home}/.local/bin $path {brew}/opt/coreutils/libexec/gnubin {brew}/bin)\n'
            path, _ = run(late, sock)
            self.assertTrue(path.startswith('macos-zshenv-path FAIL'), path)
            self.assertIn(f' {brew}/bin', path)
            self.assertIn('coreutils-gnubin', path)
            self.assertNotIn('coreutils-gnubin', run(late, sock, gnu='false')[0])  # GNU tools turned off
            self.assertIn('~/.local/bin', run('', sock)[0])  # no ~/.zshenv
            # Everything appended after the system PATH, so /usr/bin is first and nothing precedes it
            self.assertTrue(run(f'path=($path {home}/.local/bin {brew}/bin)\n', sock, gnu='false')[0]
                            .startswith('macos-zshenv-path FAIL'))
            self.assertTrue(run(good, '')[1].startswith('macos-launchd-ssh-auth-sock FAIL launchd SSH_AUTH_SOCK is unset'))
            apple = '/private/tmp/com.apple.launchd.x/Listeners'
            self.assertTrue(run(good, apple)[1].startswith('macos-launchd-ssh-auth-sock FAIL'))
            self.assertTrue(run(good, apple, molecule='/src')[1].startswith('macos-launchd-ssh-auth-sock WARN'))
            # launchd names the socket (the play sets that itself) but no agent answers on it: the job is dead
            self.assertTrue(run(good, sock, agent='2')[1].startswith(
                'macos-launchd-ssh-auth-sock FAIL no ssh-agent answers on ~/.ssh/ssh-agent.socket'))
            self.assertTrue(run(good, sock, agent='2', molecule='/src')[1].startswith('macos-launchd-ssh-auth-sock WARN'))
            self.assertEqual(run(good, sock, agent='0')[1], 'macos-launchd-ssh-auth-sock PASS ')  # keys loaded
            self.assertEqual(run(good, sock, agent='9')[1], 'macos-launchd-ssh-auth-sock PASS ')  # any other error
            # an agent that never answers (waiting on a touch, wedged) is cut off after 10 s and counts as no agent
            self.assertTrue(run(good, sock, hang='1')[1].startswith('macos-launchd-ssh-auth-sock FAIL no ssh-agent answers'))

    def test_aerospace_config_check_needs_the_managed_file(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  _aerospace_conf="$HOME/.config/aerospace/aerospace.toml"')
        end = source.index('  unset _aerospace_conf', start)
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / '.config/aerospace/aerospace.toml'
            tools = only_tools(Path(directory) / 'bin', 'grep')
            for text, expected in [(None, 'FAIL'), ('# Seeded once by Ansible; edit freely\n', 'FAIL'),
                                   ('# Ansible managed\nconfig-version = 2\n', 'PASS')]:
                with self.subTest(text=text):
                    if text is not None:
                        config.parent.mkdir(parents=True, exist_ok=True)
                        config.write_text(text)
                    result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c', 'record() { printf "%s %s\\n" "$1" "$2"; };\n'
                                             + source[start:end]], env=dict(os.environ, HOME=directory, PATH=str(tools)),
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), 'aerospace-config ' + expected)

    def test_aerospace_running_check_only_when_it_is_the_wm(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  if [[ "$_desktop_env" != aerospace ]]')
        end = source.index('\nfi\n', start)
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / 'pgrep').write_text('#!/bin/sh\n[ "$1 $2" = "-x AeroSpace" ] && exit "$RUNNING"\nexit 2\n')
            (Path(directory) / 'pgrep').chmod(0o755)
            for wm, running, molecule, expected in [('aerospace', 0, '', 'PASS'), ('aerospace', 1, '', 'FAIL'),
                                                    ('aerospace', 1, '/src', 'WARN'), ('CHANGE_ME', 1, '', 'PASS')]:
                with self.subTest(wm=wm, running=running, molecule=molecule):
                    result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c', 'record() { printf "%s %s\\n" "$1" "$2"; };'
                                             f' _desktop_env={wm};\n' + source[start:end]],
                                            env=dict(os.environ, PATH=directory,
                                                     RUNNING=str(running), MOLECULE_PROJECT_DIRECTORY=molecule),
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), 'aerospace-running ' + expected)

    def test_config_is_read_only_before_it_is_unset(self):
        # Under set -u a later "$_cfg" aborts that check's subshell, so a config.yml toggle is silently ignored
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        after = source[source.index('\nunset _cfg\n'):]
        self.assertEqual(re.findall(r'.*\$\{?_cfg\b.*', after), [])

    def test_bar_and_borders_checks_only_when_on(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        # The toggles are read near the top, where config.yml is still known, then checked further down
        read_start = source.index('_macos_cfg() {')
        read_end = source.index('unset -f _macos_cfg', read_start)
        start = source.index('  _macos_agent_state() { # process toggle_value')
        end = source.index('  unset -f _macos_agent_state', start)
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            (d / 'pgrep').write_text('#!/bin/sh\n[ "$1" = -x ] && case " $RUNNING " in *" $2 "*) exit 0;; esac\nexit 1\n')
            (d / 'pgrep').chmod(0o755)
            cfg = d / 'config.yml'
            for wm, config, running, molecule, expected in [
                    ('aerospace', '', 'sketchybar borders desktop-widgets', '', ['PASS', 'PASS', 'PASS']),
                    ('aerospace', '', 'borders desktop-widgets', '', ['FAIL', 'PASS', 'PASS']),
                    ('aerospace', '', '', '/src', ['WARN', 'WARN', 'WARN']),
                    ('aerospace', 'desktop_macos_bar: false\ndesktop_macos_borders: "no"  # off\n', '', '', ['PASS', 'PASS', 'PASS']),
                    ('aerospace', 'packages_install_binaries: false\n', '', '', ['PASS', 'PASS', 'FAIL']),
                    # every spelling Ansible's | bool reads as false
                    ('aerospace', 'desktop_macos_bar: off\ndesktop_macos_borders: FALSE\n', '', '', ['PASS', 'PASS', 'PASS']),
                    ('aerospace', 'packages_install_binaries: off\n', 'desktop-widgets', '', ['PASS', 'PASS', 'PASS']),
                    ('CHANGE_ME', '', '', '', ['PASS', 'PASS', 'PASS'])]:
                with self.subTest(wm=wm, config=config, running=running, molecule=molecule):
                    cfg.write_text(config)
                    result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c', 'record() { printf "%s %s\\n" "$1" "$2"; };'
                                             f' _desktop_env={wm}; _cfg={cfg};\n' + source[read_start:read_end]
                                             + 'unset _cfg\n' + source[start:end]],
                                            env=dict(os.environ, PATH=f'{directory}:/usr/bin:/bin', RUNNING=running,
                                                     MOLECULE_PROJECT_DIRECTORY=molecule),
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.split('\n')[:3], [f'macos-sketchybar {expected[0]}',
                                                                      f'macos-borders {expected[1]}',
                                                                      f'macos-widgets {expected[2]}'])

    def test_agent_layout_check_only_when_the_daemon_is_on(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        read_start = source.index('_macos_cfg() {')
        read_end = source.index('unset -f _macos_cfg', read_start)
        start = source.index('  _layout_json=')
        end = source.index('  unset _fix _state _macos_bar_cfg', start)
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            (d / 'pgrep').write_text('#!/bin/sh\n[ -n "$RUNNING" ]\n')
            (d / 'pgrep').chmod(0o755)
            cfg, deployed = d / 'config.yml', d / '.config/agent-layout/config.json'
            deployed.parent.mkdir(parents=True)
            on = '{\n    "open_started": true,\n    "terminal": "ghostty"\n}\n'
            for wm, config, layout, running, molecule, expected in [
                    ('aerospace', '', on, '1', '', 'PASS '),
                    ('aerospace', '', on, '', '', 'FAIL the agent-layout daemon'),
                    ('aerospace', '', on, '', '/src', 'WARN the agent-layout daemon'),
                    ('aerospace', 'desktop_agent_layout_enabled: false\n', on, '', '', 'PASS off'),
                    ('aerospace', '', on.replace('true', 'false'), '', '', 'PASS off'),
                    ('aerospace', '', on.replace('ghostty', 'terminal'), '', '', 'PASS off'),
                    ('CHANGE_ME', '', on, '', '', 'PASS off')]:
                with self.subTest(wm=wm, config=config, layout=layout, running=running, molecule=molecule):
                    cfg.write_text(config)
                    deployed.write_text(layout)
                    result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c',
                                             'record() { printf "%s %s\\n" "$2" "${3:-}"; };'
                                             f' _desktop_env={wm}; _cfg={cfg};\n' + source[read_start:read_end]
                                             + 'unset _cfg\n' + source[start:end]],
                                            env=dict(os.environ, HOME=directory, PATH=f'{directory}:/usr/bin:/bin',
                                                     RUNNING=running, MOLECULE_PROJECT_DIRECTORY=molecule),
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(result.stdout.startswith(expected), result.stdout)

    def test_an_unreadable_config_ends_the_run_with_a_message(self):
        if os.geteuid() == 0:
            self.skipTest('root can read every file')
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            (d / 'scripts').mkdir()
            shutil.copy(ROOT / 'scripts/smoke-test.sh', d / 'scripts')
            (d / 'config.yml').write_text('profile: personal\n')
            (d / 'config.yml').chmod(0)
            result = subprocess.run([BASH, str(d / 'scripts/smoke-test.sh'), '--json', '--user-only'],
                                    env=dict(os.environ, HOME=directory, TMPDIR=directory), capture_output=True, text=True)
            self.assertEqual((result.returncode, result.stdout), (2, ''))  # 1 would promise machine-state.py results
            self.assertRegex(result.stderr, r'^Error: cannot read .*config\.yml')

    def test_config_readers_match_what_ansible_reads(self):
        # The readers see config.yml as Ansible does: a value's !unsafe tag, CR line endings, quotes with trailing
        # spaces, and every boolean spelling | bool accepts. Run under macOS's bash 3.2 where it exists.
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        block = source[source.index('# Fresh checkouts have no machine-specific config'):
                       source.index('unset _cfg_tmp\n') + len('unset _cfg_tmp\n')]
        bash = '/bin/bash' if Path('/bin/bash').exists() else BASH
        show = ('"$profile" "$_desktop_env" "$_claude_home" "$_codex_work" "$_notes_enabled" "$_podman_machine" '
                '"$_user_updates_off" "$_chrome_chunk_on" "${_cfg-unset}" "$(trap -p EXIT)"')
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            (d / 'scripts').mkdir()
            (d / 'tmp').mkdir()

            def read(config):
                (d / 'config.yml').write_bytes(config.encode())
                result = subprocess.run([bash, '-euo', 'pipefail', '-c', f'PROFILE_OVERRIDE=; SCRIPT_DIR={d}/scripts\n'
                                         + block + f'printf "%s|" {show}'],
                                        env=dict(os.environ, HOME=directory, TMPDIR=str(d / 'tmp')),
                                        capture_output=True, text=True)
                self.assertEqual((result.returncode, result.stderr), (0, ''))
                self.assertEqual(list((d / 'tmp').iterdir()), [])  # the cleaned copy is gone
                return result.stdout.split('|')[:-1]

            plain = read('profile: personal\ndesktop_environment: aerospace\nclaude_default_config_dir: ~/.claude\n'
                         'rollout_enable: [desktop]\n')
            self.assertEqual(plain, ['personal', 'aerospace', '~/.claude', '', 'false', 'true', 'false',
                                     'false', 'unset', ''])
            self.assertEqual(read("profile: !unsafe 'personal'\ndesktop_environment: !unsafe aerospace\n"
                                  "claude_default_config_dir: !unsafe '~/.claude'\nrollout_enable: [desktop]\n"), plain)
            self.assertEqual(read('profile: personal\r\ndesktop_environment: aerospace\r\n'
                                  'claude_default_config_dir: "~/.claude"   \r\nrollout_enable: [desktop]\r\n'), plain)
            self.assertEqual(read("codex_work_config_dir: '~/.codex w' # work\n")[3], '~/.codex w')
            for on in ('true', '"true"', '1', "'yes'", 'On'):
                self.assertEqual(read(f'notes_enabled: {on}\n')[4], 'true', on)
            for off in ('false', '"false"', '0', "'no'", 'OFF'):
                self.assertEqual(read(f'containers_macos_machine_enabled: {off}\npackages_user_updates_enabled: {off}\n')[5:7],
                                 ['false', 'true'], off)

    def test_json_output_without_results_under_bash_3_2(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        line = next(l for l in source.splitlines() if '{"results":[%s]' in l)
        bash = '/bin/bash' if Path('/bin/bash').exists() else BASH
        result = subprocess.run([bash, '-u', '-c', 'RESULTS=(); FAILURES=0; WARNS=0\n' + line.strip()],
                                capture_output=True, text=True)
        self.assertEqual((result.stdout, result.stderr), ('{"results":[],"failures":0,"warns":0}\n', ''))

    def test_macos_git_difftool_check(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  _git_tools="$(git config --file "$_gc" --get merge.tool')
        end = source.index('  unset _git_tools', start)
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / 'config'
            tools = only_tools(Path(directory) / 'bin', 'git')
            (tools / 'vim').write_text('#!/bin/sh\n')
            (tools / 'vim').chmod(0o755)
            for text, expected in [('[merge]\n\ttool = vimdiff\n[diff]\n\ttool = vimdiff\n', 'PASS'),
                                   ('[merge]\n\ttool = meld\n[diff]\n\ttool = meld\n', 'FAIL'),
                                   ('[merge]\n\tconflictStyle = zdiff3\n', 'FAIL')]:
                with self.subTest(text=text):
                    config.write_text(text)
                    result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c', 'record() { printf "%s %s\\n" "$1" "$2"; };'
                                             f' _gc={config};\n' + source[start:end]],
                                            env=dict(os.environ, GIT_CONFIG_NOSYSTEM='1', PATH=str(tools)),
                                            capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), 'macos-git-difftool ' + expected)
            (tools / 'vim').unlink()
            config.write_text('[merge]\n\ttool = vimdiff\n[diff]\n\ttool = vimdiff\n')
            result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c', 'record() { printf "%s %s\\n" "$1" "$2"; };'
                                     f' _gc={config};\n' + source[start:end]],
                                    env=dict(os.environ, GIT_CONFIG_NOSYSTEM='1', PATH=str(tools)), capture_output=True, text=True)
            self.assertEqual(result.stdout.strip(), 'macos-git-difftool FAIL')  # no vim

    def test_ssh_auth_key_file_reads_only_the_public_key_and_the_mode(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('_hk=${SMOKE_SSH_AUTH_KEY:-')
        end = source.index('unset _hk', start)
        pub_ok, pub_bad = 'sk-ssh-ed25519@openssh.com AAAA k\n', 'ssh-rsa AAAA k\n'
        for private, pub, mode, expect in [(None, None, 0o600, 'WARN'), ('x', pub_bad, 0o600, 'WARN'), ('x', None, 0o600, 'PASS'),
                                            ('x', pub_ok, 0o644, 'WARN'), ('x', pub_ok, 0o600, 'PASS')]:
            with self.subTest(private=private, pub=pub, mode=oct(mode)), tempfile.TemporaryDirectory() as directory:
                key = Path(directory) / 'id_ed25519_sk'
                if private is not None:
                    key.write_text(private)
                    key.chmod(mode)
                if pub is not None:
                    Path(str(key) + '.pub').write_text(pub)
                result = subprocess.run(['bash', '-u', '-c',
                    'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; };\n' + source[start:end]],
                    env=dict(os.environ, HOME=directory, SMOKE_SSH_AUTH_KEY=str(key)), capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(result.stdout.startswith('ssh-auth-key-file ' + expect), result.stdout)
                if expect == 'WARN':
                    self.assertRegex(result.stdout, r'make apply CHUNK=ssh_client|chmod 600')
                    self.assertNotIn('\\~', result.stdout)
                    self.assertIn('~/id_ed25519_sk', result.stdout)

    def test_github_ssh_auth_tells_unregistered_key_from_pin_needed(self):
        """A verify-required FIDO2 key always exits 255 under BatchMode: -v output says whether GitHub knows the key."""
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('_ssh_ret=0\n_timeout_bin=')
        end = source.index('unset _ssh_ret _ssh_err', start)
        with tempfile.TemporaryDirectory() as directory:
            ssh = Path(directory) / 'ssh'
            for stderr, code, expect in [
                ('debug1: Offering public key: k ED25519-SK\\ndebug1: Server accepts key: k ED25519-SK\\n', 255, 'PASS'),
                ('debug1: Offering public key: k ED25519-SK\\ngit@github.com: Permission denied (publickey).\\n', 255, 'WARN'),
                ('ssh: connect to host github.com port 22: Network is unreachable\\n', 255, 'WARN'),
                ('', 1, 'PASS'),
            ]:
                with self.subTest(stderr=stderr, code=code):
                    ssh.write_text('#!/bin/sh\necho stdout-noise\nprintf "%s" "' + stderr + '" >&2\nexit ' + str(code) + '\n')
                    ssh.chmod(0o755)
                    result = subprocess.run(['bash', '-u', '-c',
                        'record() { printf "%s %s %s\\n" "$1" "$2" "$3"; }; ONLY=;\n' + source[start:end]],
                        env=dict(os.environ, PATH=directory + ':' + os.environ['PATH']),
                        capture_output=True, text=True)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertTrue(result.stdout.startswith('github-ssh-auth ' + expect), result.stdout)
                    if 'Permission denied' in stderr:
                        self.assertIn('make github-ssh-keys', result.stdout)

    def test_github_ssh_keys_adds_only_missing_keys_with_only_the_scopes_they_need(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / '.ssh').mkdir()
            (home / '.ssh/id_ed25519_sk.pub').write_text('sk-ssh-ed25519@openssh.com AAAAprimary yubikey-1\n')
            (home / '.ssh/id_ed25519_sk_backup.pub').write_text('sk-ssh-ed25519@openssh.com AAAAbackup yubikey-2\n')
            signing = home / '.ssh/id_ed25519_sk_signing.pub'
            signing.write_text('sk-ssh-ed25519@openssh.com AAAAsigning signing\n')
            log, scopes = home / 'gh.log', home / 'scopes'
            gh = home / 'gh'
            # Public key lists need no scope: users/alice/keys has the primary key, ssh_signing_keys has the signing key
            # once 'signed' exists. 'auth refresh' adds or removes scopes in the scopes file; -i user prints them.
            gh.write_text(f'''#!/bin/bash
echo "$*" >> {log}
case "$*" in
  "auth status"*) exit 0 ;;
  *"user --jq .login") echo alice ;;
  *"-i user") echo "X-Oauth-Scopes: $(cat {scopes})" ;;
  *users/alice/keys*) echo "ssh-ed25519 AAAAprimary" ;;
  *users/alice/ssh_signing_keys*) [ -f {home}/signed ] && echo "sk-ssh-ed25519@openssh.com AAAAsigning"; exit 0 ;;
  "auth refresh --hostname github.com --scopes "*) echo "$(cat {scopes}), ${{6//,/, }}" > {scopes} ;;
  "auth refresh --hostname github.com --remove-scopes "*) [ -f {home}/dropfail ] && exit 1; sed -i.bak "s/, $6//" {scopes} ;;
  "ssh-key add "*_signing.pub*) [ -f {home}/addfail ] && exit 1 ;;
esac
exit 0
''')
            gh.chmod(0o755)
            env = dict(os.environ, HOME=str(home), PATH=str(home) + ':' + os.environ['PATH'])

            def run(have, tty=False):
                scopes.write_text(have + '\n')
                log.write_text('')
                if tty:
                    master, slave = os.openpty()
                    try:
                        result = subprocess.run([str(ROOT / 'scripts/github-ssh-keys.sh')], env=env, capture_output=True,
                                                text=True, stdin=slave)
                    finally:
                        os.close(master)
                        os.close(slave)
                else:
                    result = subprocess.run([str(ROOT / 'scripts/github-ssh-keys.sh')], env=env, capture_output=True,
                                            text=True, stdin=subprocess.DEVNULL)
                calls = log.read_text().splitlines()
                # the script uploads private copies made before any scope step: name each by the file it was copied from
                calls = [re.sub(r'^ssh-key add \S*/github-ssh-keys\.[^/ ]+/\d+/', f'ssh-key add {home}/.ssh/', c) for c in calls]
                return result, [c for c in calls if c.startswith(('ssh-key add', 'auth refresh'))]

            add_backup = 'ssh-key add %s/.ssh/id_ed25519_sk_backup.pub --title yubikey-2 --type authentication' % home
            add_signing = 'ssh-key add %s --title signing --type signing' % signing
            # no terminal, no scopes: nothing can be added
            result, calls = run('repo')
            self.assertEqual(result.returncode, 1)
            self.assertIn('admin:public_key admin:ssh_signing_key', result.stderr)
            self.assertEqual(calls, [])
            # no terminal, authentication scope only: the authentication key is still added, then it fails for signing
            result, calls = run('repo, admin:public_key')
            self.assertEqual(result.returncode, 1)
            self.assertIn('lacks admin:ssh_signing_key', result.stderr)
            self.assertEqual(calls, [add_backup])
            # both scopes already granted: both keys added, no refresh
            result, calls = run('repo, admin:public_key, write:ssh_signing_key')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls, [add_backup, add_signing])
            # a terminal: asks for exactly the missing scope, then drops the signing scope it added
            result, calls = run('repo, admin:public_key', tty=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls, ['auth refresh --hostname github.com --scopes admin:ssh_signing_key', add_backup,
                                     add_signing, 'auth refresh --hostname github.com --remove-scopes admin:ssh_signing_key'])
            # a failed key add still drops the scope this run added
            (home / 'addfail').touch()
            result, calls = run('repo, admin:public_key', tty=True)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(calls[-1], 'auth refresh --hostname github.com --remove-scopes admin:ssh_signing_key')
            (home / 'addfail').unlink()
            # failing to drop the scope fails the run
            (home / 'dropfail').touch()
            result, calls = run('repo, admin:public_key', tty=True)
            self.assertEqual(result.returncode, 1)
            self.assertIn('could not drop admin:ssh_signing_key', result.stderr)
            (home / 'dropfail').unlink()
            # everything registered: nothing added, no scope asked for
            (home / 'signed').touch()
            (home / '.ssh/id_ed25519_sk_backup.pub').unlink()
            result, calls = run('repo')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls, [])
            self.assertNotIn('remove-scopes', result.stdout)
            # a signing scope left from an earlier run is pointed out, not dropped (that needs the browser)
            result, calls = run('repo, admin:ssh_signing_key')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(calls, [])
            self.assertIn('gh auth refresh --hostname github.com --remove-scopes admin:ssh_signing_key', result.stdout)
            # the write: form is named as such, and a key added with a scope already held still gets the note
            (home / 'signed').unlink()
            result, calls = run('repo, admin:public_key, write:ssh_signing_key')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn('remove-scopes', ' '.join(calls))  # this run granted nothing, so it drops nothing
            self.assertIn('--remove-scopes write:ssh_signing_key', result.stdout)
            (home / 'signed').touch()
            # no signing key file: says how to make one, still succeeds
            signing.unlink()
            result, calls = run('repo')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('signing key skipped (make dotfiles or make vault-signing-key)', result.stdout)

    def test_konflux_login_check(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# Konflux login (work profile)')
        end = source.index('\n# Jira through acli', start)
        readers = source[source.index('_cfg_read() { # mode key'):source.index('\nprofile="work"\n')]
        read_url = next(line for line in source.splitlines() if line.startswith('_konflux_api_url='))
        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            config = directory / 'config.yml'
            tools = directory / 'bin'
            tools.mkdir()
            calls = directory / 'calls'
            oc = tools / 'oc'
            oc.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALLS"\n'
                          'if read -r input; then echo stdin-was-open >&2; exit 8; fi\n'
                          # whoami asks the server (an expired token fails); --show-server only reads the kubeconfig
                          'case "$*" in "whoami --request-timeout=5s") exit "$OC_RC" ;;\n'
                          '  "whoami --show-server") printf "%s\\n" "$SERVER"; exit 0 ;; esac\nexit 9\n')
            oc.chmod(0o700)
            timeout = tools / 'timeout'
            timeout.write_text('#!/bin/sh\n[ "$1" = 10 ] || exit 9\n'
                               '[ "$HANG" = false ] || exit 124\nshift\nexec "$@"\n')
            timeout.chmod(0o700)

            def run(url='https://api.konflux.example.invalid:6443/', server='', rc=0, profile='work', hang=False,
                    container='', timeout_bin=True):
                config.write_text('' if url is None else yaml.safe_dump({'dotfiles_konflux_api_url': url}))
                calls.unlink(missing_ok=True)
                script = ('record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\n' + readers + '\n'
                          + read_url + '\n' + source[start:end])
                result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c', script],
                    input='unexpected input\n', env=dict(os.environ, PATH=str(tools), HOME=name,
                        _cfg=str(config), profile=profile, _timeout_bin=str(timeout) if timeout_bin else '',
                        CONTAINER=container, CALLS=str(calls),
                        SERVER=server, OC_RC=str(rc), HANG=str(hang).lower()),
                    capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, '')
                return result.stdout.strip()

            # The config reader uses awk; only explicit stubs can run oc.
            (tools / 'awk').symlink_to(shutil.which('awk'))
            for url, server in [('https://api.konflux.example.invalid:6443/',
                                 'https://api.konflux.example.invalid:6443'),
                                ('https://api.konflux.example.invalid:6443',
                                 'https://api.konflux.example.invalid:6443/')]:
                self.assertEqual(run(url=url, server=server), 'konflux-login PASS')
            warning = ('konflux-login WARN not logged in to Konflux '
                       '(https://api.konflux.example.invalid:6443/): run konflux-login')
            self.assertEqual(run(server='https://elsewhere.example.invalid'),
                             'konflux-login WARN current oc context is https://elsewhere.example.invalid, not Konflux '
                             '(https://api.konflux.example.invalid:6443/): run konflux-login')
            self.assertEqual(run(rc=1), warning)
            # the kubeconfig still names the cluster, but the token expired: not logged in
            self.assertEqual(run(server='https://api.konflux.example.invalid:6443', rc=1), warning)
            self.assertEqual(run(hang=True), warning)
            # no timeout command (a Mac without gtimeout): oc is still asked, not reported logged out
            self.assertEqual(run(url='https://api.konflux.example.invalid:6443/',
                                 server='https://api.konflux.example.invalid:6443', timeout_bin=False),
                             'konflux-login PASS')
            for options in [{'url': None}, {'url': ''}, {'profile': 'personal'}]:
                self.assertTrue(run(**options).startswith('konflux-login PASS not applicable'))
                self.assertFalse(calls.exists())
            self.assertEqual(run(container='devbox'), 'konflux-login SKIP host-only')
            self.assertFalse(calls.exists())
            oc.unlink()
            self.assertEqual(run(), 'konflux-login SKIP oc not installed')
            self.assertFalse(calls.exists())

    def test_tailscale_netbird_netfilter_check(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index("# Beside IT's NetBird")
        end = source.index('\n\n', source.index('tailscale-netbird-netfilter" "FAIL"', start))
        with tempfile.TemporaryDirectory() as directory:
            bindir = Path(directory)
            (bindir / 'netbird').write_text('#!/bin/sh\n')
            (bindir / 'tailscale').write_text('#!/bin/sh\n[ -f "$0.prefs" ] && cat "$0.prefs"\nexit 0\n')
            for f in ('netbird', 'tailscale'):
                (bindir / f).chmod(0o755)

            def run(prefs):
                if prefs is None:
                    (bindir / 'tailscale.prefs').unlink(missing_ok=True)
                else:
                    (bindir / 'tailscale.prefs').write_text(prefs)
                script = ('IS_LINUX=true; CONTAINER=\nrecord() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\n'
                          + source[start:end])
                env = dict(os.environ, PATH=f'{bindir}:{os.environ["PATH"]}', SMOKE_NETBIRD=str(bindir / 'netbird'))
                return subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', script], env=env,
                                      capture_output=True, text=True).stdout.strip()

            self.assertEqual(run('{"NetfilterMode": 0}'), 'tailscale-netbird-netfilter PASS')
            self.assertIn('tailscale-netbird-netfilter FAIL Tailscale netfilter mode 2', run('{"NetfilterMode": 2}'))
            self.assertEqual(run(None), '')  # tailscaled down: the tailscale check reports it

    @unittest.skipUnless(shutil.which('jq'), 'jq required')
    def test_tailscale_peers_routed_into_netbird_are_named(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index("# NetBird's routes sit ahead of Tailscale's table 52")
        end = source.index('  unset _ts_peers _ts_bad _ip\nfi\n', start) + len('  unset _ts_peers _ts_bad _ip\nfi\n')
        with tempfile.TemporaryDirectory() as directory:
            bindir = Path(directory)
            stubs = {'netbird': '',
                     'tailscale': 'cat "$0.json"',
                     # a made-up NetBird range, 100.120.0.0/15: routed via wt0; everything else via tailscale0
                     'ip': 'case $3 in 100.12[01].*) echo "$3 dev wt0 src 100.120.0.1";; '
                           '*) echo "$3 dev tailscale0 table 52 src 100.70.0.1";; esac'}
            for name, body in stubs.items():
                (bindir / name).write_text(f'#!/bin/sh\n{body}\n')
                (bindir / name).chmod(0o755)

            def run(status):
                (bindir / 'tailscale.json').write_text(json.dumps(status))
                script = ('IS_LINUX=true; CONTAINER=\nrecord() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\n'
                          + source[start:end])
                env = dict(os.environ, PATH=f'{bindir}:{os.environ["PATH"]}', SMOKE_NETBIRD=str(bindir / 'netbird'))
                return subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', script], env=env,
                                      capture_output=True, text=True).stdout.strip()

            def peer(*ips):
                return {'TailscaleIPs': list(ips)}

            good = {'BackendState': 'Running', 'Peer': {'a': peer('100.101.2.3', 'fd7a:115c:a1e0::1')}}
            self.assertEqual(run(good), 'tailscale-netbird-routes PASS')
            bad = {'BackendState': 'Running', 'Peer': {'a': peer('100.101.2.3'), 'b': peer('100.121.4.5')}}
            out = run(bad)
            self.assertTrue(out.startswith('tailscale-netbird-routes WARN Tailscale peers 100.121.4.5 route'), out)
            self.assertEqual(run({'BackendState': 'Stopped', 'Peer': {'b': peer('100.121.4.5')}}), '')

    def test_vpn_stranded_names_connections_a_route_change_left_behind(self):
        # The 2026-12-01 failure: Chrome opened sso.redhat.com over Wi-Fi during the NetBird sign-in, NetBird then
        # routed that address into wt0, and the pooled connection hung Jira's SSO redirect.
        helper = ROOT / 'roles/dotfiles/files/vpn-stranded'
        addrs = ('2: wlp1s0    inet 192.168.86.38/24 brd 192.168.86.255 scope global wlp1s0\n'
                 '2: wlp1s0    inet6 fd77::aaaa/64 scope global temporary\n'
                 '2: wlp1s0    inet6 fd77::bbbb/64 scope global\n'
                 '3: tailscale0    inet 100.113.35.9/32 scope global tailscale0\n'
                 '5: wt0    inet 100.90.115.235/15 scope global wt0\n'
                 '5: wt0    inet6 fd00:100:90::1/64 scope global\n'
                 '6: enp0s31f6    inet 192.168.86.40/24 scope global enp0s31f6\n'
                 '1: lo    inet 127.0.0.1/8 scope host lo\n')
        ip_stub = '''#!/usr/bin/env python3
import sys
a = sys.argv[1:]
if a[:3] == ['-o', 'addr', 'show']:
    sys.stdout.write(open(sys.argv[0] + '.addrs').read()); sys.exit(0)
assert a[:2] == ['route', 'get'], a
peer, opts = a[2], dict(zip(a[3::2], a[4::2]))
if 'oif' in opts:
    dev = opts['oif']
elif opts.get('mark') == '0x1bd00':
    dev = 'wlp1s0'  # NetBird's own sockets skip its table
elif peer.startswith(('23.48.', '10.', '2600:1408:')):
    dev = 'wt0'
elif peer.startswith('2606:dead:'):
    sys.exit(2)  # no route at all (a router advertisement ran out)
elif peer == '1.1.1.1':
    dev = 'enp0s31f6'  # a dock on the same LAN took the default route
elif peer.startswith('100.98.'):
    dev = 'tailscale0'
elif peer == '192.168.86.38':
    print('local 192.168.86.38 dev lo table local src 192.168.86.38'); sys.exit(0)
else:
    dev = 'wlp1s0'
print(f'{peer} via 192.168.86.1 dev {dev} src 192.168.86.38 uid 1000')
'''
        conns = [
            # stranded: Wi-Fi source, peer now routed into wt0
            'tcp 0 0 192.168.86.38:41000 23.48.104.40:443 users:(("chrome",pid=7,fd=30)) uid:1000',
            'udp 0 0 192.168.86.38:41001 23.48.104.59:443 users:(("chrome",pid=7,fd=31)) uid:1000',
            'tcp 0 0 [::ffff:192.168.86.38]:41011 [::ffff:23.48.104.41]:443 users:(("java",pid=9,fd=4)) uid:1000',
            'tcp 0 0 [fd77::aaaa]:41002 [2600:1408:ec00:a::1727:ae86]:443 users:(("chrome",pid=7,fd=32)) uid:1000',
            # fine: still routed the way they were opened
            'tcp 0 0 192.168.86.38:41003 13.227.180.4:443 users:(("chrome",pid=7,fd=33)) uid:1000',
            'tcp 0 0 [fd77::bbbb]:41004 [2606:4700::1]:443 users:(("curl",pid=8,fd=3)) uid:1000',
            'tcp 0 0 100.90.115.235:34190 10.4.224.1:389 uid:980',
            'tcp 0 0 100.113.35.9:22 100.98.31.15:51000 uid:0',
            'udp 0 0 100.113.35.9%tailscale0:53000 100.100.100.100:53 uid:193',  # resolved, bound to tailscale0
            'tcp 0 0 192.168.86.38:41005 23.48.104.1:443 fwmark:0x1bd00 uid:0',  # NetBird's own, marked
            'tcp 0 0 127.0.0.1:41006 127.0.0.1:631 uid:1000',
            # NetBird's own socket as a non-root ss shows it: no fwmark, but its service cgroup
            'tcp 0 0 192.168.86.38:41008 23.48.1.1:443 uid:0 cgroup:/system.slice/netbird.service',
            'tcp 0 0 192.168.86.38:41009 1.1.1.1:443 users:(("chrome",pid=7,fd=34)) uid:1000',  # Wi-Fi to dock: works
            'tcp 0 0 [fd77::bbbb]%wlp1s0:41012 [2600:1408::5]:443 uid:1000',  # bound to Wi-Fi: stays there
            'tcp 0 0 [fd77::bbbb]:41013 [2606:dead::1]:443 uid:1000',  # Wi-Fi lost its route: not a VPN question
            'tcp 0 0 192.168.86.38:41007 192.168.86.38:8080 uid:1000',
        ]
        with tempfile.TemporaryDirectory() as directory:
            bindir = Path(directory)
            (bindir / 'ip').write_text(ip_stub)
            (bindir / 'ip.addrs').write_text(addrs)
            (bindir / 'ss').write_text('#!/bin/sh\ncat "$0.out"\n')
            for f in ('ip', 'ss'):
                (bindir / f).chmod(0o755)
            env = dict(os.environ, PATH=f'{bindir}:{os.environ["PATH"]}')

            def run(lines):
                (bindir / 'ss.out').write_text(''.join(line + '\n' for line in lines))
                return subprocess.run(['bash', str(helper)], env=env, capture_output=True, text=True)

            result = run(conns)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(result.stdout.splitlines(), [
                'chrome tcp 23.48.104.40 wlp1s0 -> wt0',
                'chrome udp 23.48.104.59 wlp1s0 -> wt0',
                'java tcp 23.48.104.41 wlp1s0 -> wt0',
                'chrome tcp 2600:1408:ec00:a::1727:ae86 wlp1s0 -> wt0'])
            result = run(conns[4:])
            self.assertEqual((result.returncode, result.stdout), (0, ''), result.stderr)
            # NetBird withdrew its routes (reconnecting): a wt0 connection now routes out of Wi-Fi. It is listed, but
            # as exit 3, which the smoke check reports as a WARN rather than the stranded-into-a-tunnel FAIL.
            result = run(conns[4:] + ['tcp 0 0 100.90.115.235:34200 8.8.4.4:389 uid:980'])
            self.assertEqual((result.returncode, result.stdout),
                             (3, '? tcp 8.8.4.4 wt0 -> wlp1s0 (tunnel route gone)\n'), result.stderr)

    def test_vpn_stranded_smoke_check(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# Connections a VPN route change stranded')
        end = source.index('  unset _vs_rc _vs_out\nfi\n', start) + len('  unset _vs_rc _vs_out\nfi\n')
        with tempfile.TemporaryDirectory() as directory:
            bindir = Path(directory)
            (bindir / 'netbird').write_text('#!/bin/sh\n')
            (bindir / 'netbird').chmod(0o755)

            def run(rc, out):
                stub = bindir / 'vpn-stranded'
                stub.write_text(f'#!/bin/sh\nprintf "%s" {shlex.quote(out)}\nexit {rc}\n')
                stub.chmod(0o755)
                script = ('IS_LINUX=true; CONTAINER=\nrecord() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\n'
                          + source[start:end])
                env = dict(os.environ, SMOKE_NETBIRD=str(bindir / 'netbird'), SMOKE_VPN_STRANDED=str(stub))
                return subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', script], env=env,
                                      capture_output=True, text=True).stdout.strip()

            self.assertEqual(run(0, ''), 'vpn-stranded-connections PASS')
            out = run(1, 'chrome tcp 23.48.104.40 wlp1s0 -> wt0\nchrome udp 23.48.104.59 wlp1s0 -> wt0\n')
            self.assertTrue(out.startswith('vpn-stranded-connections FAIL connections stranded by a VPN route change'
                                           ' (they hang): chrome tcp 23.48.104.40 wlp1s0 -> wt0;chrome udp'), out)
            self.assertIn('chrome://net-internals/#sockets', out)
            out = run(3, '? tcp 10.4.224.2 wt0 -> wlp1s0\n')
            self.assertTrue(out.startswith('vpn-stranded-connections WARN VPN connections whose tunnel routes are gone'), out)
            self.assertIn('? tcp 10.4.224.2 wt0 -> wlp1s0', out)
            self.assertEqual(run(2, 'vpn-stranded: needs ss and ip'),
                             'vpn-stranded-connections SKIP vpn-stranded: needs ss and ip')

    def test_tailscale_operator_check(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index("# The packages role makes the login user Tailscale's operator")
        end = source.index('unset _ts_want\n', start)
        with tempfile.TemporaryDirectory() as directory:
            stub = Path(directory) / 'tailscale'
            env = dict(os.environ, PATH=f'{directory}:{os.environ["PATH"]}', USER='alice')
            env.pop('SUDO_USER', None)

            def run(prefs, want='alice', prefs_rc=0):
                stub.write_text(f'#!/bin/sh\nprintf %s {shlex.quote(prefs)}\nexit {prefs_rc}\n')
                stub.chmod(0o755)
                script = ('record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\nIS_LINUX=true CONTAINER= SYSTEM_ONLY=false\n'
                          f'_ts_want={shlex.quote(want)}\n' + source[start:end])
                return subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', script], env=env,
                                      capture_output=True, text=True).stdout.strip()

            self.assertEqual(run('{\n  "OperatorUser": "alice",\n  "NetfilterMode": 0\n}'), 'tailscale-operator PASS')
            self.assertIn("tailscale-operator WARN Tailscale operator is '', not alice", run('{\n  "NetfilterMode": 0\n}'))
            self.assertIn("operator is 'bob', not alice", run('{"OperatorUser": "bob"}'))
            self.assertEqual(run('{}', want=''), "tailscale-operator PASS not managed (packages_tailscale_operator: '')")
            self.assertEqual(run('', prefs_rc=1), '')  # tailscaled down: the tailscale check reports it

    def test_tailscale_trusted_zone_check_always_records_and_passes_where_nothing_applies(self):
        # make verify CHUNK=packages runs it with --user-only --only, where an unrecorded check fails the run
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# The packages role puts tailscale0 in the trusted zone')
        end = source.index('\n# Traditional scrolling', start)
        self.assertLess(source.index('if ! $SYSTEM_ONLY; then'), start)  # user scope, not the --user-only-skipped block

        def run(linux=True, tailscale=True, firewalld=True, active='active', query_rc=0, link=True, zone='trusted',
                zone_rc=0, zone_stderr='', container=''):
            with tempfile.TemporaryDirectory() as directory:
                bin_dir = only_tools(Path(directory) / 'bin', 'cat')
                stubs = {'systemctl': f'echo {active}',
                         'firewall-cmd': (f'case "$*" in *--query-interface*) exit {query_rc};; '
                                          f'*--get-zone-of-interface*) printf %s {shlex.quote(zone)}; '
                                          f'printf %s {shlex.quote(zone_stderr)} >&2; exit {zone_rc};; esac; exit 9'),
                         'ip': f'exit {0 if link else 1}'}
                if tailscale:
                    stubs['tailscale'] = 'exit 0'
                if not firewalld:
                    del stubs['firewall-cmd']
                for name, body in stubs.items():
                    (bin_dir / name).write_text(f'#!{BASH}\n{body}\n')
                    (bin_dir / name).chmod(0o755)
                script = ('record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\n'
                          f'IS_LINUX={str(linux).lower()} CONTAINER={container} SYSTEM_ONLY=false\n' + source[start:end])
                result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c', script], env={'PATH': str(bin_dir)},
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()

        self.assertEqual(run(), 'tailscale-trusted-zone PASS')
        self.assertEqual(run(link=False, zone_rc=2), 'tailscale-trusted-zone PASS')  # rule waits for the interface
        self.assertEqual(run(linux=False), 'tailscale-trusted-zone PASS not applicable (Linux firewalld only)')
        self.assertEqual(run(tailscale=False), 'tailscale-trusted-zone PASS not applicable (Tailscale not installed)')
        self.assertEqual(run(firewalld=False), 'tailscale-trusted-zone PASS not applicable (firewalld not running)')
        self.assertEqual(run(active='inactive'), 'tailscale-trusted-zone PASS not applicable (firewalld not running)')
        self.assertTrue(run(query_rc=1).startswith('tailscale-trusted-zone FAIL tailscale0 not in the permanent trusted'))
        self.assertIn('requires root', run(query_rc=253))
        self.assertIn('rc=11', run(query_rc=11))
        self.assertTrue(run(query_rc=11).startswith('tailscale-trusted-zone WARN'))
        self.assertIn("zone 'drop' at runtime", run(zone='drop'))
        for code, reply in [(253, 'Authorization failed.'), (11, 'Error: INVALID_INTERFACE: tailscale0')]:
            with self.subTest(zone_rc=code):
                out = run(zone='', zone_rc=code, zone_stderr=reply)
                self.assertTrue(out.startswith('tailscale-trusted-zone WARN'), out)
                self.assertNotIn("zone '", out)
                self.assertNotIn(reply, out)
                if code == 253:
                    self.assertIn('requires root', out)
                else:
                    self.assertIn(f'rc={code}', out)
        self.assertTrue(run(zone='', zone_rc=2).startswith('tailscale-trusted-zone WARN'))
        self.assertEqual(run(zone_stderr='a diagnostic'), 'tailscale-trusted-zone PASS')
        self.assertEqual(run(container='box'), '')  # the container run checks the container, not the host firewall

    @unittest.skipIf(os.geteuid() == 0, 'reads user settings: not as root')
    def test_scroll_direction_check_reads_touchpad_and_mouse(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# Traditional scrolling (natural scrolling off)')
        end = source.index('\nfi\n', source.index('unset _scroll', start)) + 4
        with tempfile.TemporaryDirectory() as directory:
            shell = Path(directory) / 'gnome-shell'  # stands in for /usr/bin/gnome-shell, so any host runs the GNOME branch
            shell.write_text('#!/bin/sh\n')
            shell.chmod(0o755)
            block = source[start:end].replace('/usr/bin/gnome-shell', str(shell))
            env = dict(os.environ, PATH=f'{directory}:{os.environ["PATH"]}')
            env.pop('SUDO_USER', None)

            def run(tool, body, linux=True):
                stub = Path(directory) / tool
                stub.write_text('#!/bin/sh\n' + body + '\n')
                stub.chmod(0o755)
                script = ('record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\n'
                          f'IS_LINUX={"true" if linux else "false"} CONTAINER= SYSTEM_ONLY=false\n' + block)
                return subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', script], env=env,
                                      capture_output=True, text=True).stdout.strip()

            def gnome(touchpad, mouse):
                return run('gsettings', f'case "$2" in *touchpad) echo {touchpad} ;; *mouse) echo {mouse} ;; esac')

            self.assertEqual(gnome('false', 'false'), 'scroll-direction PASS')
            self.assertIn('scroll-direction WARN GNOME natural scrolling (touchpad, mouse): true false', gnome('true', 'false'))
            self.assertIn('false true', gnome('false', 'true'))
            self.assertEqual(run('defaults', 'echo 0', linux=False), 'scroll-direction PASS')
            self.assertIn('scroll-direction WARN natural scrolling is on', run('defaults', 'echo 1', linux=False))
            self.assertIn('scroll-direction WARN', run('defaults', 'exit 1', linux=False))  # never set: macOS default is natural

    @unittest.skipUnless(sys.platform.startswith('linux'), 'reads /proc/<pid>/limits')
    def test_dbus_broker_nofile_check_reads_the_running_broker(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# The user D-Bus broker exits on EMFILE')
        end = source.index('# LUKS discard protection', start)
        with tempfile.TemporaryDirectory() as directory:
            home, bindir = Path(directory), Path(directory) / 'bin'
            bindir.mkdir()
            (home / 'unit').write_text('[Service]\n')
            stub = bindir / 'systemctl'
            stub.write_text('#!/bin/sh\ncat "$HOME/pid"\n')  # MainPID of the "broker"
            stub.chmod(0o755)

            def run(soft):
                import resource
                hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
                broker = subprocess.Popen(['sleep', '30'], preexec_fn=lambda: resource.setrlimit(
                    resource.RLIMIT_NOFILE, (min(soft, hard), hard)))
                try:
                    (home / 'pid').write_text(str(broker.pid))
                    script = 'IS_LINUX=true\nrecord() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\n' + source[start:end]
                    env = dict(os.environ, HOME=directory, PATH=f'{bindir}:{os.environ["PATH"]}',
                               SMOKE_DBUS_BROKER_UNIT=str(home / 'unit'))
                    return subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', script], env=env,
                                          capture_output=True, text=True).stdout.strip()
                finally:
                    broker.kill()
                    broker.wait()

            self.assertIn('dbus-broker-nofile WARN no open-file drop-in', run(65536))
            dropin = home / '.config/systemd/user/dbus-broker.service.d'
            dropin.mkdir(parents=True)
            (dropin / '50-nofile.conf').write_text('[Service]\nLimitNOFILE=524288\n')
            self.assertIn("open-file limit is 1024; the drop-in applies from its next start", run(1024))
            if resource_hard_allows(65536):
                self.assertEqual(run(65536), 'dbus-broker-nofile PASS')
            (home / 'pid').write_text('0')  # no running broker (MainPID 0)
            script = 'IS_LINUX=true\nrecord() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\n' + source[start:end]
            env = dict(os.environ, HOME=directory, PATH=f'{bindir}:{os.environ["PATH"]}',
                       SMOKE_DBUS_BROKER_UNIT=str(home / 'unit'))
            out = subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', script], env=env,
                                 capture_output=True, text=True).stdout.strip()
            self.assertIn('open-file limit is unknown', out)

    def test_delegate_command_runs_only_the_marketplace_copy(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# delegate (agent-baseline.md names it')
        end = source.index('\nfi\n', source.index('unset _dlg_cli', start)) + 4
        wrapper = (ROOT / 'roles/claude/templates/delegate.j2').read_text()
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            cli = home / '.claude/plugins/marketplaces/claude-skills/skills/delegate/scripts/delegate-cli'

            def run():
                script = 'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\nSYSTEM_ONLY=false CONTAINER= _claude_home=\n' + source[start:end]
                return subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', script], capture_output=True, text=True,
                                      env=dict(os.environ, HOME=directory)).stdout.strip()
            self.assertTrue(run().startswith('delegate-command WARN ' + directory + '/.local/bin/delegate missing'))
            bindir = home / '.local/bin'
            bindir.mkdir(parents=True)
            (bindir / 'delegate').write_text(wrapper.replace('{{ ansible_managed }}', 'managed')
                                             .replace('{{ claude_default_config_dir }}', f'{directory}/.claude'))
            (bindir / 'delegate').chmod(0o755)
            self.assertTrue(run().startswith('delegate-command WARN the claude-skills marketplace clone'), run())
            # no fallback: a delegate-cli elsewhere on PATH or in the working directory is never run
            (home / 'delegate-cli').write_text('#!/bin/sh\necho wrong\n')
            (home / 'delegate-cli').chmod(0o755)
            direct = subprocess.run([str(bindir / 'delegate'), '--help'], capture_output=True, text=True, cwd=directory,
                                    env=dict(os.environ, PATH=f'{directory}:{os.environ["PATH"]}'))
            self.assertEqual((direct.returncode, direct.stdout), (127, ''))
            self.assertIn('start claude once', direct.stderr)
            (cli.parents[3] / '.git').mkdir(parents=True)  # a clone from before the skill existed
            stale = subprocess.run([str(bindir / 'delegate'), '--help'], capture_output=True, text=True)
            self.assertEqual(stale.returncode, 127)
            self.assertIn('claude plugin marketplace update claude-skills', stale.stderr)
            cli.parent.mkdir(parents=True)
            cli.write_text('#!/bin/sh\n[ "$1" = --help ] && [ "$2" = x ] && echo usage && exit 0\nexit 3\n')
            cli.chmod(0o755)
            self.assertTrue(run().startswith('delegate-command FAIL delegate --help failed'), run())
            cli.write_text('#!/bin/sh\n[ "$1" = --help ] && echo usage\n')
            self.assertEqual(run(), 'delegate-command PASS')
            passed = subprocess.run([str(bindir / 'delegate'), '--help'], capture_output=True, text=True)
            self.assertEqual((passed.returncode, passed.stdout), (0, 'usage\n'))

    def test_config_readers_are_called_only_before_they_are_unset(self):
        # smoke-test.sh unsets _cfg_read/_cfg_value/_cfg_list/_cfg_yes_no once the config values are read: a check
        # further down that still calls one gets "command not found" and silently sees an empty value
        lines = (ROOT / 'scripts/smoke-test.sh').read_text().splitlines()
        unset = next(i for i, l in enumerate(lines) if l.startswith('unset -f _cfg_read'))
        late = [f'{i + 1}: {l.strip()}' for i, l in enumerate(lines[unset + 1:], unset + 1)
                if re.search(r'\b_cfg_(read|value|list|yes_no)\b', l) and not l.lstrip().startswith('#')]
        self.assertEqual(late, [])

    def test_agent_getty_check_wants_each_pair_running_and_claude_connected(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# agent-getty (docs/agent-getty.md)')
        end = source.index('unset _getty_bad', start)
        with tempfile.TemporaryDirectory() as directory:
            bindir = Path(directory)
            # a stub tmux: the servers named in UP run, and every screen reads SCREEN, then TAIL blanks it
            # writes itself (a reader that leaves early kills it with SIGPIPE, as it would tmux)
            (bindir / 'tmux').write_text('#!/bin/bash\ncase " $UP " in *" ${2#agent-getty-} "*) ;; *) exit 1 ;; esac\n'
                                         '[ "$5" = capture-pane ] && { echo "$SCREEN"; printf "%${TAIL:-0}s" ""; }\nexit 0\n')
            (bindir / 'tmux').chmod(0o755)

            # the real daemon's status line (claude remote-control 2.1.334), account renamed
            connected = '\u00b7\u2714\ufe0e\u00b7 Connected \u00b7 me\n    Capacity: 0/32 \u00b7 New sessions will be created here'

            home = bindir / 'home'
            marks = home / 'Library/Logs'  # IS_LINUX=false: agent-getty's macOS log folder
            marks.mkdir(parents=True)

            def run(pairs, up, screen=connected, tail=0, disabled=False):
                script = ('record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\nIS_LINUX=false\n'
                          f'_claude_home2_off={str(disabled).lower()}\n'
                          f'_getty_pairs=$(printf "%s\\n" {pairs})\n' + source[start:end])
                return subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', script], capture_output=True, text=True,
                                      env=dict(os.environ, PATH=f'{bindir}:{os.environ["PATH"]}', UP=up, HOME=str(home),
                                               SCREEN=screen, TAIL=str(tail))).stdout.strip()
            self.assertEqual(run('', ''), 'agent-getty PASS no pairs in agent_getty_pairs')
            self.assertEqual(run('claude/personal codex/personal agy/personal', 'claude-personal codex-personal'),
                             'agent-getty PASS')  # agy runs its own daemon
            self.assertEqual(run('claude/personal2', '', disabled=True), 'agent-getty PASS')
            self.assertIn('WARN claude-personal2 still running', run('claude/personal2', 'claude-personal2', disabled=True))
            out = run('claude/personal codex/personal', 'claude-personal')
            self.assertTrue(out.startswith('agent-getty WARN codex-personal not running'), out)
            out = run('claude/personal', 'claude-personal', 'Enable Remote Control? (y/n)')
            self.assertEqual(out, 'agent-getty WARN claude-personal runs but is not Connected to Remote Control '
                                  '(agent-getty attach claude-personal) (owner step)')
            # the consent question answered into an error is not waiting for the owner, nor a login screen with one
            for pane in ('Enable Remote Control? (y/n)\nError: Remote Control bridge failed to start',
                         'Enable Remote Control? (y/n) y\nstarting', 'Select login method:\nLogin failed'):
                self.assertFalse(run('claude/personal', 'claude-personal', pane).endswith('(owner step)'), pane)
            self.assertTrue(run('claude/personal', 'claude-personal', 'Select login method:\n  1. Claude account')
                            .endswith('(owner step)'))
            expired = 'API Error: 401 authentication_error: OAuth token has expired. · Please run /login'
            self.assertTrue(run('claude/personal', 'claude-personal', expired).endswith('(owner step)'))
            # an error or an unreadable pane is not known to be the owner's step
            self.assertEqual(run('claude/personal', 'claude-personal', 'Error: something broke'),
                             'agent-getty WARN claude-personal runs but is not Connected to Remote Control '
                             '(agent-getty attach claude-personal)')
            # a pair agent-getty marked unavailable (its account cannot have Remote Control) is reported, not warned
            # about, while the mark is fresh; a stale one (its service stopped long ago) is a plain not running again
            mark = marks / 'agent-getty-codex-work.unavailable'
            mark.write_text('Codex is signed in with an API key; Remote Control needs a ChatGPT sign-in (codex login)\n')
            reason = 'codex-work unavailable: Codex is signed in with an API key; Remote Control needs a ChatGPT sign-in'
            self.assertEqual(run('claude/personal codex/work', 'claude-personal'),
                             f'agent-getty PASS {reason} (codex login)')
            out = run('codex/personal codex/work', '')
            self.assertTrue(out.startswith('agent-getty WARN codex-personal not running'), out)
            self.assertTrue(out.endswith(f';{reason} (codex login)'), out)  # not running: no owner-step mark
            old = time.time() - 3 * 3600
            os.utime(mark, (old, old))
            out = run('claude/personal codex/work', 'claude-personal')
            self.assertTrue(out.startswith('agent-getty WARN codex-work not running'), out)
            mark.unlink()
            self.assertEqual(run('claude/work', ''), 'agent-getty PASS no pairs in agent_getty_pairs')  # not possible yet
            # a stale log line that only says Connected is not the status line
            out = run('claude/personal', 'claude-personal', 'Connected to the bridge earlier\nReconnecting...')
            self.assertTrue(out.startswith('agent-getty WARN claude-personal runs but is not Connected'), out)
            # a long outage's badge, past the countdown, is still reconnecting
            out = run('claude/personal', 'claude-personal', '·/· Reconnecting · disconnected 45s')
            self.assertTrue(out.startswith('agent-getty WARN claude-personal runs but is reconnecting'), out)
            # a session title is not the status badge
            out = run('claude/personal', 'claude-personal', f'{connected}\nfix the Reconnecting banner')
            self.assertEqual(out, 'agent-getty PASS')
            # after a network blip the daemon erases its Connected block and shows only this line (2.1.334): the
            # last status line wins
            trust = 'Trust /home/me? [y/N] y'
            reconnected = f'{trust}\n[12:59:56] Reconnected after 2s'
            self.assertEqual(run('claude/personal', 'claude-personal', reconnected), 'agent-getty PASS')
            reconnecting = '·|· Reconnecting · retrying in 1.7s · disconnected 0s'
            out = run('claude/personal', 'claude-personal', f'{connected}\n{reconnecting}')
            self.assertEqual(out, 'agent-getty WARN claude-personal runs but is reconnecting to Remote Control '
                                  '(agent-getty attach claude-personal)')
            self.assertEqual(run('claude/personal', 'claude-personal', f'{reconnecting}\n{reconnected}'),
                             'agent-getty PASS')
            self.assertEqual(run('claude/personal', 'claude-personal', f'{reconnected}\n{connected}'), 'agent-getty PASS')
            # the Reconnected line stays on screen: a later state drawn below it (here the start-up badge, or an
            # error) is not connected
            out = run('claude/personal', 'claude-personal', f'{reconnected}\n·|· Connecting · me')
            self.assertTrue(out.startswith('agent-getty WARN claude-personal runs but is not Connected'), out)
            out = run('claude/personal', 'claude-personal', f'{reconnected}\n{reconnecting}')
            self.assertTrue(out.startswith('agent-getty WARN claude-personal runs but is reconnecting'), out)
            # a long screen after the status line: a reader that stops at the match must not fail the pipe (pipefail)
            self.assertEqual(run('claude/personal', 'claude-personal', tail=1 << 20),
                             'agent-getty PASS')

    def test_macos_always_on_compares_every_pmset_key_the_role_sets(self):
        """FAIL names each AC key that still differs from the role's (disksleep and womp too); unknown, not PASS, when unread."""
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  if ! $_macos_always_on; then record "macos-always-on"')
        end = source.index('    unset _ac _ac_bad\n  fi\n', start) + len('    unset _ac _ac_bad\n  fi\n')
        custom = source[source.index('_macos_pmset_custom=false\n'):source.index('# tailscaled-daemon: the packages role')]
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            bindir = only_tools(d / 'bin', 'awk', 'grep')
            (bindir / 'pmset').write_text('#!/bin/sh\nprintf "%b" "$PMSET"\n')
            (bindir / 'pmset').chmod(0o755)
            cfg = d / 'config.yml'
            cfg.write_text('desktop_macos_always_on: true\n')
            good = 'Battery Power:\n sleep 1\nAC Power:\n womp 1\n sleep 0\n autorestart 1\n disksleep 0\n displaysleep 10\n'

            def run(pmset, on='true'):
                script = ('record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\n'
                          f'_cfg={cfg} _macos_always_on={on}\n' + custom + source[start:end])
                return subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c', script], capture_output=True, text=True,
                                      env=dict(os.environ, PATH=str(bindir), PMSET=pmset)).stdout.rstrip('\n')
            self.assertEqual(run(good), 'macos-always-on PASS ')
            self.assertEqual(run(good.replace('womp 1', 'womp 0').replace('disksleep 0', 'disksleep 10')),
                             'macos-always-on FAIL AC power womp 0, disksleep 10 (wants sleep 0, disksleep 0, autorestart 1,'
                             ' womp 1) — run: make apply CHUNK=desktop (needs sudo)')
            self.assertEqual(run(good.replace(' womp 1\n', '')), 'macos-always-on PASS ')  # not reported: the role skips it
            self.assertEqual(run('Battery Power:\n sleep 1\n'),
                             'macos-always-on SKIP unknown: pmset -g custom shows no AC Power settings')
            self.assertEqual(run(good, on='false'), 'macos-always-on PASS desktop_macos_always_on is off')
            cfg.write_text('desktop_macos_always_on: true\ndesktop_macos_always_on_pmset:\n  sleep: 5\n')
            self.assertTrue(run(good).startswith('macos-always-on SKIP unknown: desktop_macos_always_on_pmset is set'))

    def test_macos_tailscaled_daemon_and_usr_local_bin_match_the_packages_role(self):
        """PASS only when the root tasks would change nothing: the daemon is Homebrew's tailscaled, the dir is go+rx."""
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  _ts_prefix=$( (brew --prefix)')
        end = source.index('  unset _ulb _ulb_dir', start)
        readers = source[source.index('_cfg_read() { # mode key'):source.index('\nprofile="work"\n')]
        wanted = source[source.index('_ts_wanted=true\n'):source.index("grep -qiE '^desktop_macos_always_on:")]
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            bindir = only_tools(d / 'bin', 'awk', 'cmp', 'grep', 'stat')
            cfg = d / 'config.yml'
            cfg.write_text('profile: personal\n')
            ulb, prefix = d / 'usr-local-bin', d / 'prefix'
            (prefix / 'bin').mkdir(parents=True)
            ulb.mkdir()
            ulb.chmod(0o755)  # not the umask's
            for name, body in [('tailscale', 'true'), ('brew', 'echo "$PREFIX"'),
                               ('launchctl', '[ -e "$STATE/${2#system/}" ]')]:
                (bindir / name).write_text('#!/bin/sh\n' + body + '\n')
                (bindir / name).chmod(0o755)

            def run(**env):
                script = ('record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\n' + readers + '\n'
                          f'_cfg={cfg}\n_ulb_dir={ulb}\n' + wanted + source[start:end])
                return subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c', script], capture_output=True, text=True,
                                      env=dict(os.environ, PATH=str(bindir), PREFIX=str(prefix), STATE=str(d)) | env,
                                      ).stdout.rstrip('\n').split('\n')
            (bindir / 'tailscale').rename(d / 'tailscale')  # not installed yet: the apply brews it, then needs root
            self.assertTrue(run()[0].startswith('tailscaled-daemon FAIL tailscale not installed; the apply brews it'))
            self.assertNotIn('(needs sudo)', run()[0])  # a skipped brew step needs no root
            cfg.write_text('packages_brew: [git]\npackages_extra_brew:\n  - tailscale\n')
            self.assertTrue(run()[0].startswith('tailscaled-daemon FAIL tailscale not installed'))
            cfg.write_text('packages_brew: [git, jq]\n')  # a list without it: the role installs no daemon
            self.assertEqual(run()[0], 'tailscaled-daemon PASS n/a: tailscale not in packages_brew')
            cfg.write_text('packages_extra_brew: [jq]\n')  # extras alone keep the default list, which has it
            self.assertTrue(run()[0].startswith('tailscaled-daemon FAIL tailscale not installed'))
            self.assertEqual(run(PREFIX='/usr/local')[0], 'tailscaled-daemon PASS n/a: Homebrew in /usr/local')
            (prefix / 'bin/tailscale').write_text('')  # installed, though not on PATH (a bare launchd environment)
            (prefix / 'bin/tailscale').chmod(0o755)
            self.assertTrue(run()[0].startswith('tailscaled-daemon FAIL tailscaled system daemon not installed'))
            (prefix / 'bin/tailscale').unlink()
            (d / 'tailscale').rename(bindir / 'tailscale')
            self.assertTrue(run()[0].startswith('tailscaled-daemon FAIL tailscaled system daemon not installed'))
            cfg.write_text('packages_brew: [git, jq]\n')  # installed by hand, not in the lists: no apply clears a FAIL
            self.assertEqual(run()[0], 'tailscaled-daemon PASS n/a: tailscale not in packages_brew')
            cfg.write_text('profile: personal\n')
            intel = dict(PREFIX='/usr/local')  # the Homebrew link is the daemon's own path: the role skips it
            self.assertEqual(run(**intel)[0], 'tailscaled-daemon PASS n/a: Homebrew in /usr/local')
            (d / 'homebrew.mxcl.tailscale').write_text('')  # brew services runs it: the role leaves it alone
            self.assertEqual(run()[0], 'tailscaled-daemon PASS ')
            (d / 'homebrew.mxcl.tailscale').unlink()
            (d / 'com.tailscale.tailscaled').write_text('')
            (prefix / 'bin/tailscaled').write_text('v2')
            (prefix / 'bin/tailscaled').chmod(0o755)
            (ulb / 'tailscaled').write_text('v1')  # a brew upgrade since the daemon was installed
            self.assertTrue(run()[0].startswith('tailscaled-daemon FAIL the tailscaled system daemon is not Homebrew'))
            (ulb / 'tailscaled').write_text('v2')
            self.assertEqual(run(), ['tailscaled-daemon PASS ', 'usr-local-bin PASS '])
            ulb.chmod(0o751)  # others may search but not list: the role's go+rx is still to do
            self.assertTrue(run()[1].startswith(f'usr-local-bin FAIL {ulb} is mode 751'))
            ulb.chmod(0o755)

    def test_macos_aerospace_app_says_when_its_update_needs_root(self):
        """The pinned AeroSpace.app passes; an update is agent work unless the old copy or /Applications is root's."""
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  if [[ "$(printf \'%s\' "$_install_binaries_cfg"')
        end = source.index('  unset _apps_dir', start)
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            bindir = only_tools(d / 'bin', 'stat', 'tr', 'id', 'cat')
            (bindir / 'plutil').write_text('#!/bin/sh\n[ -f "$4" ] && cat "$4"\n')  # the plist holds just the version
            (bindir / 'plutil').chmod(0o755)
            apps = d / 'Applications'
            (apps / 'AeroSpace.app/Contents').mkdir(parents=True)
            info = apps / 'AeroSpace.app/Contents/Info.plist'
            cli = d / 'home/.local/bin/aerospace'
            cli.parent.mkdir(parents=True)

            def set_cli(version):
                cli.write_text(f'#!/bin/sh\necho "aerospace CLI client version: {version} abc"\n')
                cli.chmod(0o755)

            (bindir / 'timeout').write_text(f'#!{BASH}\nshift\nexec "$@"\n')
            (bindir / 'timeout').chmod(0o755)

            def run(want='0.21.3-Beta', binaries='', timeout='timeout'):
                script = ('record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\n'
                          f'_apps_dir={apps} _aerospace_want={want} _install_binaries_cfg={binaries}'
                          f' _timeout_bin={timeout}\n'
                          + source[start:end])
                return subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c', script], capture_output=True, text=True,
                                      env=dict(os.environ, PATH=str(bindir), HOME=str(d / 'home'))).stdout.strip()
            info.write_text('0.21.3-Beta')
            set_cli('0.21.3-Beta')
            self.assertEqual(run(), 'macos-aerospace-app PASS')
            self.assertEqual(run(binaries='False'), 'macos-aerospace-app PASS packages_install_binaries is off')
            self.assertTrue(run(want="''").startswith('macos-aerospace-app SKIP unknown'))
            self.assertEqual(run(timeout="''"), 'macos-aerospace-app SKIP unknown: no timeout command to bound '
                                                'aerospace --version')
            set_cli('0.20.0')  # the role reinstalls both when the CLI alone is off the pin
            self.assertEqual(run(), 'macos-aerospace-app FAIL ~/.local/bin/aerospace is not 0.21.3-Beta — run: '
                                    'make apply CHUNK=packages NOSUDO=1')
            cli.unlink()
            self.assertIn('~/.local/bin/aerospace is not', run())
            set_cli('0.21.3-Beta')
            info.write_text('0.20.0')
            self.assertEqual(run(), 'macos-aerospace-app FAIL AeroSpace.app is 0.20.0, not 0.21.3-Beta — run: '
                                    'make apply CHUNK=packages NOSUDO=1')
            apps.chmod(0o555)  # /Applications not writable: the role copies it in with sudo
            try:
                self.assertIn('replacing the app needs root — run: make apply CHUNK=packages (needs sudo)', run())
                info.write_text('0.21.3-Beta')
                set_cli('0.20.0')  # only the user's CLI is off: no root needed
                self.assertTrue(run().endswith('— run: make apply CHUNK=packages NOSUDO=1'))
            finally:
                apps.chmod(0o755)

    def test_podman_machine_registry_login_is_unknown_without_the_machine(self):
        """Root's registry logins in the machine: FAIL when missing, unknown when the machine cannot be asked."""
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  if ! $_podman_machine; then record "podman-machine-registry-login"')
        end = source.index('    unset _pmr_out _pmr_unknown _pmr_reg _pmr_rc', start)
        end = source.index('  fi\n', end) + len('  fi\n')
        with tempfile.TemporaryDirectory() as directory:
            bindir = Path(directory)
            # a stub podman: the machine state from STATE; logged in to the registries in LOGGED, no answer for DOWN
            (bindir / 'podman').write_text(
                '#!/bin/sh\n[ "$2" = inspect ] && { echo "$STATE"; exit 0; }\n'
                'reg=${4##* }\ncase " $DOWN " in *" $reg "*) exit 255 ;; esac\n'
                'case " $LOGGED " in *" $reg "*) echo me; exit 0 ;; esac\n'
                '[ -n "$BROKEN" ] && { echo "Error: cannot read auth.json" >&2; exit 125; }\n'
                'echo "Error: not logged into $reg" >&2; exit 125\n')
            (bindir / 'podman').chmod(0o755)
            (bindir / 'timeout').write_text('#!/bin/sh\nshift\nexec "$@"\n')
            (bindir / 'timeout').chmod(0o755)

            def run(registries='registry.redhat.io', state='running', logged='', down='', machine='true',
                    timeout='timeout', broken=''):
                script = ('record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\n'
                          f'_timeout_bin={timeout}\n'
                          f'_podman_machine={machine} _podman_machine_name=m _pm_registries="{registries}"\n'
                          + source[start:end])
                return subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c', script], capture_output=True, text=True,
                                      env=dict(os.environ, PATH=f'{bindir}:/usr/bin:/bin', STATE=state,
                                               LOGGED=logged, DOWN=down, BROKEN=broken)).stdout.strip()
            self.assertEqual(run(machine='false'),
                             'podman-machine-registry-login PASS containers_macos_machine_enabled is off')
            self.assertTrue(run(registries='').startswith('podman-machine-registry-login PASS no registries'))
            self.assertEqual(run(state='stopped'),
                             'podman-machine-registry-login SKIP unknown: the podman machine is not running')
            self.assertEqual(run(logged='registry.redhat.io'), 'podman-machine-registry-login PASS')
            self.assertEqual(run(), 'podman-machine-registry-login FAIL root in the podman machine is not logged in to '
                                    'registry.redhat.io — run: make apply CHUNK=containers (needs the YubiKey; '
                                    'a registry with no vault token: relogin)')
            self.assertEqual(run(down='registry.redhat.io'), 'podman-machine-registry-login SKIP unknown: podman '
                                                             'machine ssh could not tell for registry.redhat.io(rc=255)')
            self.assertEqual(run(broken='1'), 'podman-machine-registry-login SKIP unknown: podman '
                                              'machine ssh could not tell for registry.redhat.io(rc=125)')
            self.assertEqual(run(timeout="''"), 'podman-machine-registry-login SKIP unknown: no timeout command to '
                                                'bound podman machine ssh')
            two = 'registry.redhat.io\nquay.io'
            self.assertIn('not logged in to quay.io —', run(registries=two, logged='registry.redhat.io'))
            self.assertEqual(run(registries='bad;x\nquay.io', logged='quay.io'),  # an odd name is never sent
                             'podman-machine-registry-login PASS')

    def test_macos_hostname_check_wants_a_name_not_ending_in_local(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  # A HostName that is not .local')
        snippet = source[start:source.index('  unset _hn\n', start)]
        with tempfile.TemporaryDirectory() as directory:
            stub = Path(directory, 'scutil')
            stub.write_text('#!/bin/sh\n[ -n "$NAME" ] && echo "$NAME" || exit 1\n')
            stub.chmod(0o755)
            for name, want in (('', 'WARN'), ('mini.local', 'WARN'), ('mini.Local', 'WARN'), ('mini', 'PASS'),
                               ('mini.example', 'PASS')):
                with self.subTest(name=name):
                    script = f'record() {{ echo "$1 $2"; }}\n_scutil={shlex.quote(str(stub))}\n{snippet}'
                    out = subprocess.run(['bash', '-euc', script], env=dict(os.environ, NAME=name),
                                         capture_output=True, text=True, check=True).stdout
                    self.assertEqual(out.strip(), f'macos-hostname {want}')

    def test_macos_auto_updates_check_names_each_switch_not_as_wanted(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('  # macOS updates download and install themselves')
        end = source.index('    unset _au _au_bad', start)
        end = source.index('  fi\n', end) + len('  fi\n')
        with tempfile.TemporaryDirectory() as directory:
            bindir = Path(directory)
            # a stub defaults: the value named in VALUES as key=value, unset when named in UNSET, else 1
            (bindir / 'defaults').write_text(
                '#!/bin/sh\ncase " $UNSET " in *" $3 "*) exit 1 ;; esac\n'
                'for kv in $VALUES; do [ "${kv%%=*}" = "$3" ] && { echo "${kv#*=}"; exit 0; }; done\necho 1\n')
            (bindir / 'defaults').chmod(0o755)
            # a stub softwareupdate --schedule: on or off as SCHEDULE says
            (bindir / 'softwareupdate').write_text(
                '#!/bin/sh\n[ "$1" = --schedule ] || exit 2\n[ "$SCHEDULE" = fail ] && exit 1\n'
                'echo "Automatic checking for updates is turned $SCHEDULE"\n')
            (bindir / 'softwareupdate').chmod(0o755)

            def run(values='AutomaticallyInstallMacOSUpdates=0', unset='', enabled='true', schedule='off'):
                script = (f'record() {{ printf "%s %s %s\\n" "$1" "$2" "${{3:-}}"; }}\n_macos_auto_updates={enabled}\n'
                          + source[start:end])
                return subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', script], capture_output=True, text=True,
                                      env=dict(os.environ, PATH=f'{bindir}:{os.environ["PATH"]}', VALUES=values,
                                               UNSET=unset, SCHEDULE=schedule)).stdout.strip()
            self.assertEqual(run(), 'macos-auto-updates PASS')
            # softwareupdated drops the key once checking is on: softwareupdate --schedule decides
            self.assertEqual(run(unset='AutomaticCheckEnabled', schedule='on'), 'macos-auto-updates PASS')
            self.assertEqual(run(unset='AutomaticCheckEnabled'),
                             'macos-auto-updates WARN AutomaticCheckEnabled is unset — run: make apply CHUNK=desktop '
                             '(needs sudo)')
            # the schedule answers only for the check key, and a failing softwareupdate warns without aborting
            self.assertEqual(run(unset='AutomaticDownload', schedule='on'),
                             'macos-auto-updates WARN AutomaticDownload is unset — run: make apply CHUNK=desktop '
                             '(needs sudo)')
            self.assertEqual(run(unset='AutomaticCheckEnabled', schedule='fail'),
                             'macos-auto-updates WARN AutomaticCheckEnabled is unset — run: make apply CHUNK=desktop '
                             '(needs sudo)')
            # an explicit off is off, whatever the schedule says
            self.assertEqual(run('AutomaticallyInstallMacOSUpdates=0 AutomaticCheckEnabled=0', schedule='on'),
                             'macos-auto-updates WARN AutomaticCheckEnabled is off — run: make apply CHUNK=desktop '
                             '(needs sudo)')
            # macOS installing (and so restarting) by itself, a download switched off and an unset check
            self.assertEqual(run('AutomaticallyInstallMacOSUpdates=1 AutomaticDownload=0', 'AutomaticCheckEnabled'),
                             'macos-auto-updates WARN AutomaticCheckEnabled is unset, AutomaticDownload is off, '
                             'AutomaticallyInstallMacOSUpdates is on — run: make apply CHUNK=desktop (needs sudo)')
            self.assertEqual(run('AutomaticDownload=0', enabled='false'),
                             'macos-auto-updates PASS desktop_macos_auto_updates is off')

    @unittest.skipUnless(shutil.which('zsh'), 'zsh required')
    def test_remote_control_check_names_only_launchers_without_the_flag(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index("# Remote Control: the owner's personal homes")
        end = source.index('unset _csi_dirs', start)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home / '.zshrc').write_text('\n'.join([
                'echo "Restored session: Tue Nov 24"',  # macOS Terminal's /etc/zshrc_Apple_Terminal prints this
                'good() { claude --remote-control --dangerously-skip-permissions "$@"; }',
                'bad() { claude --dangerously-skip-permissions "$@"; }',
                'bad2() { command claude "$@"; }',
                'bad3() { ~/.local/bin/claude --dangerously-skip-permissions "$@"; }',
                'claude() { command claude "$@"; }',  # the instance guard passes everything through
                'note() { echo "run make claude first"; }',
                # the config dir ends in .claude: that is an argument of the launcher, not claude's own --flag
                'cper() { claude_personal /home/u/.claude --chrome "$@"; }',
                'clauded() { claude_personal /home/u/.claude --chrome "$@"; }', '']))
            script = ('record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\n_csi_dirs=()\n'
                      '_claude_home=; _claude_home2=; _claude_home2_off=${HOME2_OFF:-false}\n' + source[start:end])
            out = subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', script], env=dict(os.environ, HOME=directory),
                                 capture_output=True, text=True).stdout.strip()
            self.assertTrue(out.startswith('claude-remote-control WARN'), out)
            self.assertIn('shell function bad starts', out)
            self.assertIn('shell function bad2 starts', out)
            self.assertIn('shell function bad3 starts', out)
            for fine in ('good', 'claude', 'note', 'cper', 'clauded'):
                self.assertNotIn(f'function {fine} ', out)
            self.assertNotIn('Restored session', out)
            (home / '.zshrc').write_text('good() { claude --remote-control "$@"; }\n')
            out = subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', script], env=dict(os.environ, HOME=directory),
                                 capture_output=True, text=True).stdout.strip()
            self.assertEqual(out, 'claude-remote-control PASS')
            (home / '.claude').mkdir()
            (home / '.claude/settings.json').write_text('{"remoteControlAtStartup": false}')  # the owner's choice
            out = subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', script], env=dict(os.environ, HOME=directory),
                                 capture_output=True, text=True).stdout.strip()
            self.assertEqual(out, 'claude-remote-control PASS')
            (home / '.claude/settings.json').write_text('{}')
            (home / '.claude/settings.json').write_text('{"remoteControlAtStartup": true}')
            (home / '.claude-per2').mkdir()
            (home / '.claude-per2/settings.json').write_text('{}')  # a leftover home on a machine without personal2
            off = subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', script],
                                 env=dict(os.environ, HOME=directory, HOME2_OFF='true'), capture_output=True, text=True)
            self.assertEqual(off.stdout.strip(), 'claude-remote-control PASS', off.stderr)
            (home / '.claude/settings.json').write_text('{}')
            out = subprocess.run(['bash', '-eu', '-o', 'pipefail', '-c', script], env=dict(os.environ, HOME=directory),
                                 capture_output=True, text=True).stdout.strip()
            self.assertIn('.claude: remoteControlAtStartup not set', out)

    def test_session_continuity_counts_only_sessions_older_than_the_pam_files(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('if $IS_LINUX && command -v who &>/dev/null; then\n  # Only a session that began')
        end = source.index('\n# Dev tool presence', start)
        with tempfile.TemporaryDirectory() as directory:
            tools = only_tools(Path(directory) / 'bin', 'awk', 'date', 'sort', 'tail')
            (tools / 'who').write_text('#!/bin/sh\nprintf "%s\\n" "$WHO"\n')
            (tools / 'stat').write_text('#!/bin/sh\n[ -n "$PAM_MTIME" ] && echo "$PAM_MTIME"\n[ -n "$PAM_MTIME" ]\n')
            for name in ('who', 'stat'):
                (tools / name).chmod(0o755)
            script = ('record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\nIS_LINUX=true\n' + source[start:end])

            def run(who, mtime):
                env = dict(os.environ, PATH=str(tools), WHO=who, PAM_MTIME=mtime, TZ='UTC')
                out = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c', script], env=env, capture_output=True, text=True)
                self.assertEqual(out.returncode, 0, out.stderr)
                return out.stdout.strip()
            mtime = subprocess.run(['date', '-u', '-d', '2026-12-25 13:57', '+%s'], capture_output=True, text=True,
                                   env=dict(os.environ, TZ='UTC')).stdout.strip()
            old = 'u pts/1 2026-12-25 13:50 . 1 (100.64.0.1)'
            new = 'u pts/2 2026-12-25 14:30 . 2 (100.64.0.1)'
            console = 'u tty2 2026-12-08 08:56 . 3'
            tmux = 'u pts/3 2026-12-25 13:00 . 4 (tmux(9).%1)'
            # a session that began after the last change to the PAM files already runs the new stack
            self.assertEqual(run(new, mtime), 'pam-session-continuity PASS')
            self.assertEqual(run('\n'.join([new, console, tmux]), mtime), 'pam-session-continuity PASS')
            out = run('\n'.join([old, new]), mtime)
            self.assertTrue(out.startswith('pam-session-continuity WARN 1 active SSH session'), out)
            # no readable mtime, or a start that cannot be dated: the session still counts
            self.assertTrue(run(new, '').startswith('pam-session-continuity WARN 1 '))
            self.assertTrue(run('u pts/4 sometime x . 5 (100.64.0.1)', mtime).startswith('pam-session-continuity WARN 1 '))
            # a start that reads as in the future (a December session seen in January) is not trusted: it counts
            self.assertTrue(run('u pts/5 2099-01-01 00:00 . 6 (100.64.0.1)', mtime).startswith('pam-session-continuity WARN 1 '))
            self.assertEqual(run(console, mtime), 'pam-session-continuity PASS')

    def test_scripts_run_on_macos_bash_3(self):
        """macOS /bin/bash is 3.2: no ${var,,}/${var^^} case conversion, declare -A or mapfile."""
        import re
        for name in ('smoke-test.sh', 'preflight.sh', 'vault-init.sh', 'ssh-keys.sh', 'github-ssh-keys.sh'):
            text = (ROOT / 'scripts' / name).read_text()
            for pattern in (r'\$\{[A-Za-z_][A-Za-z0-9_]*(,,|\^\^)\}', r'\bdeclare -A\b', r'\b(mapfile|readarray)\b'):
                self.assertIsNone(re.search(pattern, text), f'{name}: bash 4 construct {pattern}')


class ChunkVerifyTests(unittest.TestCase):
    """Checks a chunk's verify list maps: a correct apply can PASS them, and they do not pass on state the chunk did not set."""

    SOURCE = (ROOT / 'scripts/smoke-test.sh').read_text()

    def slice(self, start, end):
        a = self.SOURCE.index(start)
        return self.SOURCE[a:self.SOURCE.index(end, a)]

    def run_snippet(self, script, path, env=None):
        result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c',
                                 'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\n' + script],
                                env=dict(os.environ, PATH=path, **(env or {})), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    @staticmethod
    def stub(bindir, name, body):
        (bindir / name).write_text('#!/bin/sh\n' + body)
        (bindir / name).chmod(0o755)

    def test_fqin_enforcement_passes_when_the_override_is_off(self):
        snippet = self.slice('# FQIN enforcement: the user-level', '\n# Pull policy')
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            bindir = only_tools(d / 'bin', 'grep')
            self.stub(bindir, 'podman', 'exit 0\n')
            system = d / 'registries.conf'
            system.write_text('unqualified-search-registries = ["docker.io"]\n')
            script = snippet.replace('/etc/containers/registries.conf', str(system))

            def run(enforce, override):
                head = (f'IS_LINUX=true; HOME={directory}; _containers_enforce_fqin={enforce}\n'
                        f'_fqin_override={override}\n')
                return self.run_snippet(head + script, str(bindir))

            self.assertTrue(run('true', 'no').startswith('fqin-enforcement PASS not enforced'), run('true', 'no'))
            self.assertTrue(run('true', 'yes').startswith('fqin-enforcement WARN'), run('true', 'yes'))
            self.assertTrue(run('false', 'yes').startswith('fqin-enforcement PASS FQIN enforcement disabled'))
            dropin = d / '.config/containers/registries.conf.d'
            dropin.mkdir(parents=True)
            (dropin / '50-fqin.conf').write_text('unqualified-search-registries = []\n')
            self.assertEqual(run('true', 'yes'), 'fqin-enforcement PASS')

    def test_ssh_bootstrap_key_must_decode(self):
        snippet = self.slice('_ak="$HOME/.ssh/authorized_keys"', 'unset _ak')
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            (d / '.ssh').mkdir()
            subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(d / 'key')], check=True)
            public = (d / 'key.pub').read_text()
            for key, good in [('ssh-ed25519 truncated', False), ('restrict ' + public, False), (public, True)]:
                (d / '.ssh/authorized_keys').write_text(key)
                out = self.run_snippet('check_perms() { :; }\n' + snippet, os.environ['PATH'],
                                       {'HOME': directory, 'SCRIPT_DIR': str(ROOT / 'scripts')})
                self.assertEqual('authorized-keys-ed25519 PASS' in out, good, out)

    def test_usbguard_explicitly_disabled(self):
        snippet = self.slice('  # USBGuard (verify', '  # bpfman.socket enabled')
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            self.stub(d, 'usbguard', 'exit 0')
            self.stub(d, 'systemctl', """
case "$1" in
  is-active) echo "${STATE% *}" ;;
  is-enabled) [ "${STATE#* }" = not-found ] || echo "${STATE#* }" ;;
  show) [ "${STATE#* }" = not-found ] && echo not-found ;;
esac
exit 1
""")
            for state, good in [('inactive disabled', True), ('inactive enabled', False), ('active disabled', False),
                                ('active enabled', False), ('inactive not-found', True), ('', False)]:
                if state == 'inactive not-found':
                    (d / 'usbguard').unlink()
                out = self.run_snippet('_usbguard_enabled=false\n' + snippet, str(d), {'STATE': state})
                for name in ['usbguard', 'usbguard-implicit-policy', 'usbguard-yubikey-rule']:
                    self.assertIn(name + (' PASS' if good else ' FAIL'), out)

    def test_sshd_port_checks_read_slow_producers_whole(self):
        """semanage and ss still writing when the port line matches must not turn into a FAIL (SIGPIPE under pipefail)."""
        snippet = self.slice('if [[ -n "$_ssh_port" ]] && command -v semanage', '\n    fi\n    if [[ "$zone" == "drop" ]]')
        with tempfile.TemporaryDirectory() as directory:
            bindir = Path(directory) / 'bin'
            bindir.mkdir()
            self.stub(bindir, 'semanage', 'echo "ssh_port_t tcp 722"; sleep 0.3; echo "other_t tcp 1"\n')
            self.stub(bindir, 'ss', 'echo "LISTEN 0 128 0.0.0.0:722 *:* users:((\\"sshd\\",pid=1,fd=4))"; sleep 0.3; echo "LISTEN 0 128 0.0.0.0:80"\n')
            out = self.run_snippet('_ssh_port=722\n' + snippet, f'{bindir}:{os.environ["PATH"]}')
            self.assertEqual(out.splitlines(), ['selinux-ssh-port PASS ', 'sshd-port-bound PASS'])
            self.stub(bindir, 'ss', 'echo "LISTEN 0 128 0.0.0.0:80"\n')
            self.assertIn('sshd-port-bound FAIL', self.run_snippet('_ssh_port=722\n' + snippet,
                                                                  f'{bindir}:{os.environ["PATH"]}'))

            for addr, proc in [('0.0.0.0:722', 'other'), ('[::]:1722', 'sshd'), ('*:722', 'sshd-helper')]:
                self.stub(bindir, 'ss', f'echo \'LISTEN 0 128 {addr} *:* users:(("{proc}",pid=1,fd=3))\'\n')
                self.assertIn('sshd-port-bound FAIL', self.run_snippet('_ssh_port=722\n' + snippet,
                                                                      f'{bindir}:{os.environ["PATH"]}'))

    def test_kernel_lockdown_needs_the_boot_argument_not_only_secure_boot(self):
        snippet = self.slice('  # Kernel lockdown (system_kernel_lockdown', '  # Secure Boot (informational')
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            bindir = only_tools(d / 'bin', 'grep', 'cat')
            files = {name: d / name for name in ('lockdown', 'proc', 'etc')}
            files['lockdown'].write_text('none [integrity] confidentiality\n')
            script = (snippet.replace('/sys/kernel/security/lockdown', str(files['lockdown']))
                      .replace('/proc/cmdline', str(files['proc'])).replace('/etc/kernel/cmdline', str(files['etc'])))

            def run(proc, etc, grubby=True, intended='integrity', csb='false'):
                files['proc'].write_text(proc + '\n')
                files['etc'].write_text(etc + '\n')
                (bindir / 'grubby').unlink(missing_ok=True)
                if grubby:
                    self.stub(bindir, 'grubby', 'exit 0\n')
                head = f'_lockdown_intended={intended}; _csb_non_fedora={csb}\n'
                return self.run_snippet(head + script, str(bindir))

            self.assertEqual(run('root=x lockdown=integrity quiet', 'lockdown=integrity'), 'kernel-lockdown PASS')
            self.assertIn('reboot pending', run('root=x quiet', 'root=x lockdown=integrity'))
            self.assertIn('make apply CHUNK=sys_lockdown', run('root=x quiet', 'root=x'))
            self.assertIn('WARN', run('root=x lockdown=integrityX', 'root=x'))  # a whole argument, not a prefix
            self.assertEqual(run('root=x', 'root=x', grubby=False), 'kernel-lockdown PASS')  # Debian: role sets no args
            self.assertEqual(run('root=x', 'root=x', csb='true'), 'kernel-lockdown PASS')  # RHEL CSB: IT's boot config
            self.assertEqual(run('root=x', 'root=x', intended="''"), 'kernel-lockdown PASS')  # opted out

    def test_aide_baseline_passes_only_with_aide_and_its_database(self):
        snippet = self.slice('  # aide-baseline (sys_optional verify)', '  # Setuid binary scan timer')
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            bindir = only_tools(d / 'bin', 'grep')
            aide = d / 'aide'
            aide.mkdir()
            script = snippet.replace('/var/lib/aide', str(aide))

            def run(enabled, rpm_rc=0, csb='false'):
                self.stub(bindir, 'rpm', f'exit {rpm_rc}\n')
                return self.run_snippet(f'_aide_enabled={enabled}; _csb_non_fedora={csb}\n' + script, str(bindir))

            self.assertTrue(run('false', rpm_rc=1).startswith('aide-baseline PASS not enabled'))
            self.assertTrue(run('true', csb='true').startswith('aide-baseline PASS RHEL CSB'))
            self.assertIn('aide is not installed', run('true', rpm_rc=1))
            self.assertIn('no baseline', run('true'))
            (aide / 'aide.db.gz').write_text('')
            self.assertEqual(run('true'), 'aide-baseline PASS')

    def test_setuid_scan_timer_honors_disabled_without_probing(self):
        snippet = self.slice('  # Setuid binary scan timer', '  # Chrony NTS:')
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            bindir = only_tools(d / 'bin', 'grep')
            release = d / 'os-release'
            release.write_text('ID=fedora\n')
            calls = d / 'calls'
            self.stub(bindir, 'systemctl', 'echo "$*" >> "$CALLS"\n'
                      'case "$1" in\ncat) exit "$DEPLOYED_RC";;\n'
                      'is-enabled) exit "$ENABLED_RC";;\nis-active) exit "$ACTIVE_RC";;\nesac\n')
            snippet = snippet.replace('/etc/os-release', str(release))
            for deployed in (0, 1):
                with self.subTest(disabled=True, deployed=deployed):
                    calls.unlink(missing_ok=True)
                    result = self.run_snippet('_setuid_scan_enabled=false; _csb_non_fedora=false\n' + snippet,
                        str(bindir), dict(CALLS=str(calls), DEPLOYED_RC=str(deployed), ENABLED_RC='1', ACTIVE_RC='1'))
                    self.assertEqual(result, 'setuid-scan-timer PASS not applicable (disabled)')
                    self.assertFalse(calls.exists())
            for deployed, enabled, active, expected in ((0, 0, 0, 'PASS'), (0, 0, 1, 'WARN'),
                                                       (0, 1, 1, 'WARN'), (1, 1, 1, 'WARN')):
                with self.subTest(deployed=deployed, enabled=enabled, active=active):
                    result = self.run_snippet('_setuid_scan_enabled=true; _csb_non_fedora=false\n' + snippet,
                        str(bindir), dict(CALLS=str(calls), DEPLOYED_RC=str(deployed),
                                          ENABLED_RC=str(enabled), ACTIVE_RC=str(active)))
                    self.assertTrue(result.startswith('setuid-scan-timer ' + expected), result)

    def test_luks_keyfile_on_an_unencrypted_partition_is_not_a_pass(self):
        snippet = self.slice('  # Stale rd.luks.key param', '  _ssh_port=""  # empty so')
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            bindir = d / 'bin'
            bindir.mkdir()
            boot = d / 'boot'
            boot.mkdir()
            cmdline = d / 'cmdline'
            # findmnt -n -o TARGET|SOURCE -S <dev>: mounted only when the env names the device
            self.stub(bindir, 'findmnt', '[ "$5" = "$MOUNTED_DEV" ] || exit 1\n'
                      '[ "$3" = TARGET ] && echo "$MOUNT_AT" || echo /dev/nvme0n1p2\n')
            self.stub(bindir, 'lsblk', 'printf "%s\\n" $DEV_TYPES\n')
            script = snippet.replace('/proc/cmdline', str(cmdline)).replace('/boot/keyfile', str(boot / 'absent-legacy'))

            def run(arg, mounted='', types='part disk'):
                cmdline.write_text(f'BOOT_IMAGE=/vmlinuz root=/dev/mapper/r {arg} quiet\n')
                env = {'MOUNTED_DEV': mounted, 'MOUNT_AT': str(boot), 'DEV_TYPES': types}
                return self.run_snippet(script, f'{bindir}:{os.environ["PATH"]}', env)

            key = 'rd.luks.key=1111-2222=/keyfile:UUID=bd7a'
            out = run(key, mounted='UUID=bd7a')  # /boot itself, file absent: the audit's case
            self.assertTrue(out.startswith('luks-no-keyfile WARN rd.luks.key still points at keyfile /keyfile'), out)
            self.assertIn('system_remove_luks_key: true', out)
            (boot / 'keyfile').write_text('secret')
            self.assertTrue(run(key, mounted='UUID=bd7a').startswith('luks-no-keyfile FAIL'))
            self.assertEqual(run(key), 'luks-no-keyfile PASS')  # key device not mounted: a removable key
            self.assertEqual(run(key, mounted='UUID=bd7a', types='crypt part disk'), 'luks-no-keyfile PASS')
            self.assertIn('no keyfile device suffix', run('rd.luks.key=/etc/luks.key'))
            self.assertEqual(run('rd.luks.key=/k:/dev/sdz1'), 'luks-no-keyfile PASS')
            # lsblk still writing when the match is found must not turn an encrypted volume into a FAIL (SIGPIPE
            # under pipefail): this was a load-dependent flake.
            self.stub(bindir, 'lsblk', 'echo crypt\nsleep 0.3\necho part\necho disk\n')
            self.assertEqual(run(key, mounted='UUID=bd7a'), 'luks-no-keyfile PASS')


class BrowserCheckTests(unittest.TestCase):
    """The browser checks (browser-cli, claude-in-chrome-default, chrome-native-hosts, chrome-debug-port,
    playwright-extension), run alone from smoke-test.sh with a fake HOME and stubbed tools."""

    def setUp(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# Browser control by agents')
        self.block = source[start:source.index('unset _browser_cli _browser_cli_dl', start)]
        self.dir = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.dir)
        self.home = self.dir / 'home'
        self.stubs = self.dir / 'stubs'
        self.stubs.mkdir()
        (self.home / '.local/bin').mkdir(parents=True)
        self.chrome = self.dir / 'chrome'
        self.chrome.write_text('')
        self.marker = self.home / '.config/laptop-setup/playwright-cli/INSTALL-INCOMPLETE'
        self.log = self.dir / 'cli.log'
        self.stub('ss', '')
        self.stub('lsof', '')
        self.stub('ps', '')
        # timeout runs the command (on macOS it exists only with coreutils, which would turn browser-cli into WARN)
        self.stub('timeout', 'shift; exec "$@"')
        # only these host tools, so what else the host has (coreutils, a real playwright-cli, Chrome) cannot matter
        self.tools = only_tools(self.dir / 'tools', 'mktemp', 'rm', 'head', 'tail', 'tr', 'grep', 'awk',
                                'mkdir', 'cat')
        (self.tools / 'python3').symlink_to(sys.executable)

    def stub(self, name, body, directory=None):
        path = (directory or self.stubs) / name
        path.write_text('#!/bin/sh\n' + body + '\n')
        path.chmod(0o755)

    def wrapper(self, open_ok=True):
        # records each call with the agent id it was given, and leaves a scratch directory as the wrapper does
        self.stub('playwright-cli',
                  f'echo "$CLAUDE_CODE_SESSION_ID $*" >> {shlex.quote(str(self.log))}\n'
                  f'mkdir -p "$HOME/.cache/playwright-cli/agents/smoketest/output"\n'
                  + ('exit 0' if open_ok else 'case "$*" in *open*) echo "chrome crashed" >&2; exit 1;; esac'),
                  self.home / '.local/bin')

    def run_block(self, linux=True, molecule='', home1=None, extra_env=None):
        prelude = ('set -euo pipefail\n'
                   'record() { printf "%s|%s|%s\\n" "$1" "$2" "${3:-}"; }\n'
                   f'CONTAINER="" SYSTEM_ONLY=false IS_LINUX={"true" if linux else "false"} '
                   f'SCRIPT_DIR={shlex.quote(str(ROOT / "scripts"))}\n'
                   '_browser_cli=yes _browser_cli_dl=yes _bc_home2="$HOME/.claude-per2" _bc_home2_off=false\n'
                   f'_bc_home1={shlex.quote(home1 or str(self.home / ".claude"))} '
                   f'_bc_chrome={shlex.quote(str(self.chrome))}\n')
        env = {'HOME': str(self.home), 'LC_ALL': 'C',
               'PATH': f'{self.stubs}:{self.home}/.local/bin:{self.tools}'}
        if molecule:
            env['MOLECULE_PROJECT_DIRECTORY'] = molecule
        env.update(extra_env or {})
        result = subprocess.run([BASH, '-c', prelude + self.block], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return {line.split('|')[0]: line.split('|', 2)[1:] for line in result.stdout.splitlines()}

    def test_browser_cli_states(self):
        self.chrome.unlink()
        self.assertEqual(self.run_block()['browser-cli'], ['PASS', 'not applicable (Chrome not installed)'])
        self.chrome.write_text('')
        self.assertEqual(self.run_block()['browser-cli'][0], 'FAIL')  # not installed
        self.assertEqual(self.run_block(molecule='/m')['browser-cli'][0], 'WARN')
        self.wrapper()
        self.marker.parent.mkdir(parents=True)
        self.marker.write_text('playwright-cli 0.1.25 install started')
        status, detail = self.run_block()['browser-cli']
        self.assertEqual(status, 'FAIL')
        self.assertIn('install incomplete', detail)
        self.assertEqual(self.run_block(molecule='/m')['browser-cli'][0], 'WARN')
        self.marker.unlink()
        self.assertEqual(self.run_block()['browser-cli'][0], 'PASS')
        calls = self.log.read_text().splitlines()
        self.assertEqual(len(calls), 2)
        self.assertRegex(calls[0], r'^smoke-test -s=smoke-\d+-\d+ open about:blank$')
        self.assertEqual(calls[1].split()[:3], ['smoke-test', calls[0].split()[1], 'close'])
        self.assertFalse((self.home / '.cache/playwright-cli/agents/smoketest').exists())  # nothing left behind
        self.wrapper(open_ok=False)
        status, detail = self.run_block()['browser-cli']
        self.assertEqual(status, 'FAIL')
        self.assertIn('chrome crashed', detail)
        self.assertEqual(self.run_block(molecule='/m')['browser-cli'][0], 'WARN')

    def test_browser_cli_launches_no_chrome_on_macos(self):
        # a Chrome started as a child makes App Management blame its parent (gtimeout, tmux, the terminal) every run
        self.wrapper()
        for env in ({'LAPTOP_AUTO_APPLY_RUNNING': '1'}, {}):
            status, detail = self.run_block(linux=False, extra_env=env)['browser-cli']
            self.assertEqual(status, 'PASS')
            self.assertIn('not run on macOS', detail)
            self.assertFalse(self.log.exists())  # the wrapper was never called
        self.wrapper(open_ok=False)  # Linux, the auto-apply job included, still opens it
        self.assertEqual(self.run_block(extra_env={'LAPTOP_AUTO_APPLY_RUNNING': '1'})['browser-cli'][0], 'FAIL')
        self.assertEqual(self.run_block()['browser-cli'][0], 'FAIL')

    def test_claude_in_chrome_homes_include_the_home_root_state(self):
        key = 'claudeInChromeDefaultEnabled'
        for name in ['.claude', '.claude-per2']:
            (self.home / name).mkdir()
            (self.home / name / '.claude.json').write_text(json.dumps({key: False}))
        self.assertEqual(self.run_block()['claude-in-chrome-default'][0], 'PASS')
        (self.home / '.claude.json').write_text(json.dumps({key: True}))  # plain claude, desktop app, IDEs
        status, detail = self.run_block()['claude-in-chrome-default']
        self.assertEqual(status, 'WARN')
        self.assertIn(f'true in {self.home}:', detail)
        # another default home: ~/.claude.json is not the claude.ai login's, so it is not read
        self.assertEqual(self.run_block(home1=str(self.home / '.claude-alt'))['claude-in-chrome-default'][0], 'PASS')
        (self.home / '.claude-per2/.claude.json').write_text(json.dumps({key: True}))
        self.assertIn('.claude-per2', self.run_block()['claude-in-chrome-default'][1])

    def test_a_crashed_browser_guard_warns_and_the_checks_go_on(self):
        real = shlex.quote(str(self.tools / 'python3'))
        for mode, name in [('cic', 'claude-in-chrome-default'), ('hosts', 'chrome-native-hosts')]:
            with self.subTest(mode=mode):
                self.stub('python3', f'[ "$3" = {mode} ] && exit 1\nexec {real} "$@"')
                checks = self.run_block()
                self.assertEqual(checks[name], ['WARN', f'the check did not run (browser-guard.py {mode})'])
                self.assertEqual(checks['chrome-debug-port'][0], 'PASS')  # the last check of the block still ran

    def test_debug_port_on_linux_matches_browser_processes(self):
        self.assertEqual(self.run_block()['chrome-debug-port'][0], 'PASS')
        self.stub('ss', 'echo \'LISTEN 0 10 127.0.0.1:8080 0.0.0.0:* users:(("node",pid=7,fd=3))\'')
        self.assertEqual(self.run_block()['chrome-debug-port'][0], 'PASS')
        self.stub('ss', 'echo \'LISTEN 0 10 127.0.0.1:9222 0.0.0.0:* users:(("chrome",pid=8,fd=3))\'')
        status, detail = self.run_block()['chrome-debug-port']
        self.assertEqual(status, 'WARN')
        self.assertIn('127.0.0.1:9222', detail)

    def test_debug_port_warns_when_the_port_lister_is_missing(self):
        # no ss (Linux) or lsof (macOS) leaves empty output, which must not count as no listener
        (self.stubs / 'ss').unlink()
        (self.stubs / 'lsof').unlink()
        for linux, tool in ((True, 'ss'), (False, 'lsof')):
            with self.subTest(tool=tool):
                self.assertEqual(self.run_block(linux=linux)['chrome-debug-port'],
                                 ['WARN', f'the check did not run (no {tool} to list listening ports)'])

    def test_debug_port_on_macos_matches_exact_names_or_the_debugging_flag(self):
        header = 'COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME'
        listeners = [r'Google\x20Drive 100 u 9u IPv4 0 0t0 TCP 127.0.0.1:7000 (LISTEN)',
                     r'Microsoft\x20Teams 200 u 9u IPv4 0 0t0 TCP 127.0.0.1:7001 (LISTEN)',
                     r'Electron 300 u 9u IPv4 0 0t0 TCP 127.0.0.1:7002 (LISTEN)']
        self.stub('lsof', 'printf "%s\\n" ' + ' '.join(shlex.quote(line) for line in [header] + listeners))
        self.stub('ps', 'echo "300 /Applications/Thing.app/Thing"')
        self.assertEqual(self.run_block(linux=False)['chrome-debug-port'][0], 'PASS')
        self.stub('ps', 'echo "300 /Applications/Thing.app/Thing --remote-debugging-port=9333"')
        status, detail = self.run_block(linux=False)['chrome-debug-port']
        self.assertEqual(status, 'WARN')
        self.assertIn('Electron 127.0.0.1:7002', detail)
        self.assertNotIn('Drive', detail)
        self.stub('ps', 'echo "300 /Applications/Thing.app/Thing"')
        self.stub('lsof', 'printf "%s\\n" ' + ' '.join(
            shlex.quote(line) for line in [header, r'Google\x20Chrome 400 u 9u IPv4 0 0t0 TCP 127.0.0.1:9222 (LISTEN)']))
        status, detail = self.run_block(linux=False)['chrome-debug-port']
        self.assertEqual(status, 'WARN')
        self.assertIn('Google Chrome 127.0.0.1:9222', detail)

class LoginTests(unittest.TestCase):
    def test_github_auth_never_runs_when_secret_service_is_locked_or_unknown(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        block = source[source.index('# GitHub CLI authenticated'):source.index('# registry.redhat.io authenticated')]
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            tools = only_tools(home / 'bin', 'grep')
            calls = home / 'calls'
            gh = tools / 'gh'
            gh.write_text('#!/bin/sh\nprintf gh >> "$CALLS"\nexit "${GH_RC:-0}"\n')
            gh.chmod(0o700)
            for tool, value in [('busctl', 'b'), ('gdbus', 'variant')]:
                path = tools / tool
                match = 'GetAll*'
                answers = ('locked) echo "a{sv} 1 \\"Locked\\" b true" ;; *) echo "a{sv} 1 \\"Locked\\" b false" ;; esac\n'
                           if value == 'b' else 'locked) echo "({\'Locked\': <true>},)" ;; *) echo "({\'Locked\': <false>},)" ;; esac\n')
                path.write_text('#!/bin/sh\ncase "$*" in *"/org/freedesktop/secrets/collection/login"*' + match
                                + ') state=${LOGIN:-$KEYRING} ;; *"/org/freedesktop/secrets/aliases/default"*' + match
                                + ') state=$KEYRING ;; *) exit 99 ;; esac\n'
                                'case "$state" in error) exit 1 ;; malformed) echo unknown ;; ' + answers)
                path.chmod(0o700)

            def run(state, linux=True, **extra):
                calls.write_text('')
                result = subprocess.run([BASH, '-eu', '-c',
                    'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\n'
                    'exec_cmd() { "$@" </dev/null; }\n' + block],
                    env={'HOME': directory, 'PATH': str(tools), 'CALLS': str(calls),
                         'IS_LINUX': 'true' if linux else 'false', 'KEYRING': state, '_timeout_bin': '', **extra},
                    capture_output=True, text=True, timeout=5, check=True)
                self.assertEqual(result.stderr, '')
                return result.stdout.strip()

            for fallback in [False, True]:
                if fallback:
                    (tools / 'busctl').rename(tools / 'busctl-disabled')
                self.assertEqual(run('locked'), 'gh-auth WARN unknown: keyring locked')
                self.assertEqual(calls.read_text(), '')
                for state in ['error', 'malformed']:
                    self.assertEqual(run(state), 'gh-auth WARN unknown: keyring status unavailable')
                    self.assertEqual(calls.read_text(), '')
                self.assertEqual(run('unlocked'), 'gh-auth PASS')
                self.assertEqual(calls.read_text(), 'gh')
            self.assertEqual(run('locked', linux=False), 'gh-auth PASS')
            self.assertEqual(calls.read_text(), 'gh')
            # gh uses the login collection, and the default one only where there is no login (gh-keyring-guard)
            self.assertEqual(run('unlocked', LOGIN='locked'), 'gh-auth WARN unknown: keyring locked')
            self.assertEqual(calls.read_text(), '')
            self.assertEqual(run('unlocked', LOGIN='error'), 'gh-auth PASS')
            # a token from the environment or gh's own file needs no keyring
            for variable in ['GH_TOKEN', 'GITHUB_TOKEN']:
                self.assertEqual(run('locked', **{variable: 'x'}), 'gh-auth PASS')
                # toolbox does not pass the variable to gh inside the container; distrobox does
                self.assertEqual(run('locked', CONTAINER='dev', **{variable: 'x'}), 'gh-auth WARN unknown: keyring locked')
                distrobox = tools / 'distrobox'
                distrobox.write_text('#!/bin/sh\n')
                distrobox.chmod(0o700)
                self.assertEqual(run('locked', CONTAINER='dev', **{variable: 'x'}), 'gh-auth PASS')
                distrobox.unlink()
            hosts = home / '.config/gh/hosts.yml'
            hosts.parent.mkdir(parents=True)
            hosts.write_text('github.com:\n    user: x\n')
            self.assertEqual(run('locked'), 'gh-auth WARN unknown: keyring locked')
            hosts.write_text('github.com:\n    oauth_token: x\n')
            self.assertEqual(run('locked'), 'gh-auth PASS')
            hosts.unlink()
            # a failure is not proof of a logout, and a hung gh is stopped
            self.assertIn('offline, or not authenticated', run('unlocked', GH_RC='1'))
            self.assertEqual(run('unlocked', GH_RC='124'), 'gh-auth WARN unknown: gh auth status timed out')
            limit = tools / 'limit'
            limit.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$HOME/limits"\nshift\nexec "$@"\n')
            limit.chmod(0o700)
            self.assertEqual(run('unlocked', _timeout_bin=str(limit)), 'gh-auth PASS')
            self.assertIn('30 gh auth status', (home / 'limits').read_text().splitlines())
            (tools / 'gdbus').rename(tools / 'gdbus-disabled')
            self.assertEqual(run('locked'), 'gh-auth WARN unknown: keyring status unavailable')
            self.assertEqual(calls.read_text(), '')

    def test_shared_login_check(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# Shared login catalog:')
        block = source[start:source.index('unset _logins_out _logins_bad\nfi\n', start) + len('unset _logins_out _logins_bad\nfi\n')]
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            tools = only_tools(home / 'bin', 'python3')
            installed = home / '.local/bin'
            installed.mkdir(parents=True)
            logins = installed / 'logins'
            calls = home / 'calls'
            env = dict(HOME=directory, PATH=str(tools), ONLY=',logins,', SYSTEM_ONLY='false', CONTAINER='', CALLS=str(calls))

            def run(**overrides):
                result = subprocess.run([BASH, '-eu', '-c',
                    'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }\n' + block],
                    env=dict(env, **overrides), input='stdin must be closed', capture_output=True, text=True, check=True)
                self.assertEqual(result.stderr, '')
                return result.stdout.strip()

            self.assertEqual(run(), 'logins WARN logins tool not installed: make dotfiles')
            logins.write_text('#!/bin/sh\n[ "$*" = --json ] || exit 99\n'
                              'if read -r value; then exit 98; fi\nprintf yes >> "$CALLS"\nprintf "%s" "$ROWS"\n')
            logins.chmod(0o700)
            for rows, expected in [([], 'logins PASS'),
                ([{'name': 'agy', 'state': 'n/a', 'fix': 'agy'}], 'logins PASS'),
                ([{'name': 'ci-registry', 'state': 'expiring', 'fix': 'ci-login'},
                  {'name': 'claude', 'state': 'unknown', 'fix': 'claude auth login'}],
                 'logins WARN ci-registry: expiring (run: ci-login); claude: unknown (run: claude auth login)')]:
                self.assertEqual(run(ROWS=json.dumps({'logins': rows})), expected)
            before = calls.read_text()
            self.assertEqual(run(CONTAINER='dev'), 'logins SKIP host-only')
            self.assertEqual(run(SYSTEM_ONLY='true'), '')
            self.assertEqual(run(ONLY=',gh-auth,'), '')
            self.assertEqual(calls.read_text(), before)
            self.assertIn('WARN login status unavailable', run(ROWS='invalid'))
        self.assertNotIn('LOGIN_CHECKS', source)
        self.assertNotIn('--logins', source)


class DriveSyncSmokeTests(unittest.TestCase):
    """drive-sync-auth and drive-sync-push: systemd on Linux, the LaunchAgent's last exit code on macOS, n/a on work machines;
    drive-pull-readonly: the pull-only accounts (drive_sync_readonly_accounts)."""

    RO_OK = '[drive-owner-ro]\ntype = drive\nscope = drive.readonly\ntoken = {}\n'
    NOT_ONLY = ('drive-owner-ro is not exactly one type = drive with one scope = drive.readonly, at most one token and no other '
                'setting;')

    @staticmethod
    def token_digest(conf_text):
        """What drive-pull auth records: the hash of the refresh_token field of the first token line (the whole value without
        one), with a newline."""
        match = re.search(r'^\s*token\s*[=:]\s*(.*?)\s*$', conf_text, re.M)
        value = match.group(1) if match else ''
        field = re.search(r'"refresh_token"\s*:\s*"[^"]*"', value)
        return hashlib.sha256(((re.sub(r'\s+', '', field.group(0)) if field else value) + '\n').encode()).hexdigest()

    def run_block(self, linux, profile='personal', accounts='owner', job='', systemd='', container='',
                  command=False, ro='', ro_conf='', pull=True, conf='.config/rclone/drive-sync.conf', marker=True,
                  marker_text=None, conf_mode=None, tools=(), in_container=False):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# Drive sync (docs/drive-sync.md): a token per account')
        end = source.index('unset _drive_accounts', start)
        with tempfile.TemporaryDirectory() as directory:
            d = Path(directory)
            home, stubs = d / 'home', d / 'bin'
            (home / conf).parent.mkdir(parents=True)
            # a work machine holds no write remote: a test that wants one adds it in ro_conf
            write = '' if profile == 'work' else '[drive-owner]\ntype = drive\ntoken = {}\n'
            (home / conf).write_text(write + ro_conf)
            if ro and pull:
                (home / '.local/bin').mkdir(parents=True, exist_ok=True)
                (home / '.local/bin/drive-pull').write_text('#!/bin/sh\n')
                (home / '.local/bin/drive-pull').chmod(0o755)
            only_tools(stubs, 'awk', 'sed', 'head', 'id', 'cut', *(tools or (('sha256sum',) if shutil.which('sha256sum') else ('shasum',))))  # macOS has shasum, not sha256sum
            if marker:  # drive-pull auth leaves one per account it enrolled: the hash of the token it got from the consent
                (home / '.local/state/drive-pull').mkdir(parents=True)
                for account in ro.split():
                    (home / '.local/state/drive-pull' / f'{account}.enrolled').write_text(
                        marker_text if marker_text is not None else f'token-sha256 {self.token_digest(ro_conf)} 2026-12-17T00:00:00Z\n')
            if conf_mode == 'dangling':  # a link to nowhere: the config is there but cannot be read, not missing
                (home / conf).unlink()
                (home / conf).symlink_to(d / 'nowhere')
            elif conf_mode is not None:
                (home / conf).chmod(conf_mode)
            # systemctl --user is-failed/is-enabled --quiet <unit>: true when SYSTEMD names "<verb>:<unit>".
            # systemctl --user is-active <unit> answers like systemd: "active" (token is-active:<unit>), "activating"
            # (activating:<unit>), an error with no output (error:<unit>), or "inactive" with exit 3
            (stubs / 'systemctl').write_text(
                '#!/bin/sh\nif [ "$2" = is-active ]; then\n'
                '  case " $SYSTEMD " in *" is-active:$3 "*) echo active; exit 0 ;; *" activating:$3 "*) echo activating; exit 0 ;;\n'
                '    *" error:$3 "*) echo "Failed to connect to bus" >&2; exit 1 ;; esac\n'
                '  echo inactive; exit 3\nfi\n'
                'case " $SYSTEMD " in *" $2:$4 "*) exit 0 ;; esac\nexit 1\n')
            # launchctl print gui/<uid>/<label>: the job's state, "Could not find service" (rc 113) when it is not loaded,
            # or an unrelated error (JOB=error)
            (stubs / 'launchctl').write_text('#!/bin/sh\n[ "$JOB" != error ] || { echo "Operation not permitted" >&2; exit 5; }\n'
                                             'if [ "$JOB" = absent ]; then case $2 in gui/*) echo "Could not find domain" >&2; exit 112;; esac; JOB=; fi\n'
                                             '[ -n "$JOB" ] || { echo "Could not find service" >&2; exit 113; }\n'
                                             'case $2 in gui/*) printf "%b\\n" "$JOB" ;; '
                                             '*) echo "Could not find domain" >&2; exit 113 ;; esac\n')
            for name in ('systemctl', 'launchctl'):
                (stubs / name).chmod(0o755)
            if 'plist' in job:
                (home / '.local/share/laptop-setup/launchd').mkdir(parents=True)
                (home / '.local/share/laptop-setup/launchd/com.laptop-setup.drive-sync-push.plist').write_text('')
                job = job.replace('plist', '')
            if command:
                (home / '.local/bin').mkdir(parents=True, exist_ok=True)
                (home / '.local/bin/drive-sync').write_text('')
            for flag, unit in (('unitfile', 'timer'), ('servicefile', 'service')):
                if flag in systemd:
                    (home / '.config/systemd/user').mkdir(parents=True, exist_ok=True)
                    (home / f'.config/systemd/user/drive-sync-push.{unit}').write_text('')
            result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c',
                'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; };'
                f' IS_LINUX={str(linux).lower()} CONTAINER={container!r} _in_container={str(in_container).lower()} _drive_accounts=$DA _drive_ro_accounts=$DRO'
                f' _drive_conf={str(home / conf)!r}'
                f' profile={profile!r};\n' + source[start:end]],
                env={'PATH': str(stubs), 'HOME': str(home), 'JOB': job, 'SYSTEMD': systemd, 'DA': accounts, 'DRO': ro},
                capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return dict(line.split(' ', 1) for line in result.stdout.splitlines())

    def test_linux_push_unit(self):
        self.assertEqual(self.run_block(True, systemd='is-enabled:drive-sync-push.timer')['drive-sync-push'], 'PASS ')
        self.assertTrue(self.run_block(True, systemd='is-failed:drive-sync-push.service')['drive-sync-push']
                        .startswith('FAIL'))
        self.assertTrue(self.run_block(True)['drive-sync-push'].startswith('WARN'))
        self.assertEqual(self.run_block(True, accounts='owner\npartner')['drive-sync-auth'],
                         'WARN not authorized on this machine: partner (drive-sync auth <account>, or make '
                         'vault-drive-token on a machine that is)')

    def test_macos_reads_the_launch_agents_last_exit_code(self):
        loaded = 'gui/501/com.laptop-setup.drive-sync-push = {\n\tstate = not running\n'
        self.assertEqual(self.run_block(False, job=loaded + '\tlast exit code = 0\n')['drive-sync-push'], 'PASS ')
        self.assertEqual(self.run_block(False, job=loaded + '\tlast exit code = (never exited)\n')['drive-sync-push'],
                         'PASS ')
        self.assertEqual(self.run_block(False, job=loaded + '\tlast exit code = 1\n')['drive-sync-push'],
                         'FAIL the last push failed (exit 1): ~/.local/state/log/drive-sync-push.log')
        self.assertTrue(self.run_block(False)['drive-sync-push'].startswith('WARN the com.laptop-setup.drive-sync-push '
                                                                             'LaunchAgent is not loaded'))
        self.assertEqual(self.run_block(False)['drive-sync-auth'], 'PASS ')

    def test_work_machines_are_not_applicable_unless_a_push_is_left(self):
        na = {'drive-sync-auth': 'PASS not applicable (work machine)',
              'drive-sync-push': 'PASS not applicable (work machine)',
              'drive-pull-readonly': 'PASS not applicable (no drive_sync_readonly_accounts)'}
        for linux in (True, False):
            for accounts in ('', 'owner'):
                self.assertEqual(self.run_block(linux, profile='work', accounts=accounts), na)
        warn = 'WARN leftover personal Drive push on a work machine: make apply CHUNK=drive_sync'
        self.assertEqual(self.run_block(True, profile='work', systemd='is-enabled:drive-sync-push.timer')
                         ['drive-sync-push'], warn)
        self.assertEqual(self.run_block(False, profile='work', job='plist')['drive-sync-push'], warn)
        self.assertEqual(self.run_block(True, profile='work', command=True)['drive-sync-push'], warn)
        self.assertEqual(self.run_block(True, profile='work', accounts='')['drive-sync-auth'], na['drive-sync-auth'])

    def test_read_only_token_presence_on_any_profile(self):
        warn = 'WARN read-only not authorized on this machine: owner (drive-pull auth <account>)'
        for profile in ('work', 'personal'):
            for linux in (True, False):
                with self.subTest(profile=profile, linux=linux):
                    got = self.run_block(linux, profile=profile, accounts='', ro='owner',
                                         ro_conf=self.RO_OK.replace('token = {}\n', ''))
                    self.assertEqual(got['drive-sync-auth'], warn)
                    got = self.run_block(linux, profile=profile, accounts='', ro='owner', ro_conf=self.RO_OK)
                    self.assertEqual(got['drive-sync-auth'], 'PASS ')
                    self.assertEqual(got['drive-pull-readonly'], 'PASS ')
        # a write account that lacks its token keeps its exact message, and the read-only one is added to it
        got = self.run_block(True, accounts='owner\npartner', ro='kid', ro_conf='[drive-kid-ro]\nscope = drive.readonly\n')
        self.assertEqual(got['drive-sync-auth'], 'WARN not authorized on this machine: partner (drive-sync auth <account>, '
                         'or make vault-drive-token on a machine that is); read-only not authorized on this machine: kid '
                         '(drive-pull auth <account>)')
        self.assertEqual(self.run_block(True, accounts='owner', ro='kid', ro_conf=self.RO_OK.replace('owner', 'kid'))
                         ['drive-sync-auth'], 'PASS ')
        self.assertEqual(self.run_block(True, profile='work', accounts='', ro='owner', container='dev')['drive-sync-auth'],
                         'SKIP host only')

    def test_pull_readonly_check(self):
        work = dict(profile='work', accounts='', ro='owner')
        for linux in (True, False):
            self.assertEqual(self.run_block(linux, ro_conf=self.RO_OK, **work)['drive-pull-readonly'], 'PASS ')
        fail = 'FAIL {} make apply CHUNK=drive_sync'
        # the section is not scoped drive.readonly only: another scope, a second scope, or none at all
        for text in ('scope = drive.file\n', 'scope = drive.readonly\nscope = drive\n', 'scope = drive\nscope = drive.readonly\n', ''):
            with self.subTest(text=text):
                got = self.run_block(True, ro_conf='[drive-owner-ro]\ntype = drive\n' + text, **work)
                self.assertEqual(got['drive-pull-readonly'], fail.format(self.NOT_ONLY))
        # the scope of another section does not count for this one
        got = self.run_block(True, ro_conf='[drive-owner-ro]\ntype = drive\n[drive-other]\nscope = drive.readonly\n', **work)
        self.assertIn(self.NOT_ONLY, got['drive-pull-readonly'])
        # the drive-pull command is missing
        self.assertEqual(self.run_block(True, ro_conf=self.RO_OK, pull=False, **work)['drive-pull-readonly'],
                         fail.format('~/.local/bin/drive-pull is missing;'))
        # no section yet: a warning, not a failure
        self.assertEqual(self.run_block(True, ro_conf='', **work)['drive-pull-readonly'],
                         'WARN drive-owner-ro is not configured yet (make apply CHUNK=drive_sync);')

    def test_pull_readonly_reads_the_config_like_rclone_does(self):
        # rclone takes key = value and key: value (the first of either splits the line); the section must hold one type
        # = drive and one scope = drive.readonly, however they are written
        work = dict(profile='work', accounts='', ro='owner')
        head = '[drive-owner-ro]\n'
        bad = {'a colon scope after the read-only one': head + 'type = drive\nscope = drive.readonly\nscope: drive\n',
               'a colon scope before it': head + 'type = drive\nscope: drive\nscope = drive.readonly\n',
               'a mixed separator scope': head + 'type = drive\nscope = drive.readonly\nscope :drive\n',
               'a repeated read-only scope': head + 'type = drive\nscope = drive.readonly\nscope: drive.readonly\n',
               'an upper-case key': head + 'type = drive\nscope = drive.readonly\nSCOPE = drive\n',
               'a colon scope that is not read-only': head + 'type = drive\nscope: drive.file\n',
               'no type': head + 'scope = drive.readonly\n',
               'another type': head + 'type = crypt\nscope = drive.readonly\n',
               'a second type': head + 'type = drive\ntype: local\nscope = drive.readonly\n',
               'two tokens': head + 'type = drive\nscope = drive.readonly\ntoken = {}\ntoken: {}\n'}
        for case, text in bad.items():
            with self.subTest(case):
                got = self.run_block(True, ro_conf=text, **work)
                self.assertEqual(got['drive-pull-readonly'], f'FAIL {self.NOT_ONLY} make apply CHUNK=drive_sync')
        good = {'colons': head + 'type: drive\nscope: drive.readonly\ntoken: {}\n',
                'blanks': head + '  type  :  drive  \n scope : drive.readonly\n token :{}\n',
                'comments': head + '# scope = drive\n; scope: drive\ntype = drive\nscope = drive.readonly\ntoken = {}\n'}
        for case, text in good.items():
            with self.subTest(case):
                got = self.run_block(True, ro_conf=text, **work)
                self.assertEqual((got['drive-sync-auth'], got['drive-pull-readonly']), ('PASS ', 'PASS '))

    def test_a_token_nobody_enrolled_is_not_authorized(self):
        # the token is there under a read-only scope line, but drive-pull auth never wrote its marker here
        for profile in ('work', 'personal'):
            with self.subTest(profile):
                got = self.run_block(True, profile=profile, accounts='', ro='owner', ro_conf=self.RO_OK, marker=False)
                self.assertEqual(got['drive-sync-auth'],
                                 'WARN read-only not authorized on this machine: owner (drive-pull auth <account>)')
                got = self.run_block(True, profile=profile, accounts='', ro='owner', ro_conf=self.RO_OK)
                self.assertEqual(got['drive-sync-auth'], 'PASS ')

    def test_a_marker_counts_only_for_the_token_it_names(self):
        ok = self.token_digest(self.RO_OK)
        warn = 'WARN read-only not authorized on this machine: owner (drive-pull auth <account>)'
        for case, text in (('the old marker format', 'enrolled\n'), ('empty', ''), ('no hash', 'token-sha256\n'),
                           ('another token', f'token-sha256 {self.token_digest("token = other")} t\n'),
                           ('wrong tag', f'sha256 {ok} t\n')):
            for profile in ('work', 'personal'):
                with self.subTest(case, profile=profile):
                    got = self.run_block(True, profile=profile, accounts='', ro='owner', ro_conf=self.RO_OK, marker_text=text)
                    self.assertEqual(got['drive-sync-auth'], warn)
        # rclone rewrites the access token and expiry on a refresh: the enrolment stays
        refreshed = self.RO_OK.replace('{}', '{"access_token":"a2","refresh_token":"r","expiry":"2"}')
        enrolled = self.token_digest('token = {"refresh_token":"r"}')
        got = self.run_block(True, accounts='', ro='owner', ro_conf=refreshed, marker_text=f'token-sha256 {enrolled} t\n')
        self.assertEqual(got['drive-sync-auth'], 'PASS ')
        # a token pasted after the consent (the marker names the hash of the one that came out of it)
        got = self.run_block(True, accounts='', ro='owner', ro_conf=self.RO_OK.replace('{}', '{"pasted":1}'),
                             marker_text=f'token-sha256 {ok} t\n')
        self.assertEqual(got['drive-sync-auth'], warn)
        got = self.run_block(True, accounts='', ro='owner', ro_conf=self.RO_OK, marker_text=f'token-sha256 {ok} t\n')
        self.assertEqual(got['drive-sync-auth'], 'PASS ')
        # macOS without sha256sum: shasum -a 256 gives the same hash
        if shutil.which('shasum'):
            got = self.run_block(False, accounts='', ro='owner', ro_conf=self.RO_OK, tools=('shasum',))
            self.assertEqual(got['drive-sync-auth'], 'PASS ')

    def test_a_token_line_rclone_would_read_differently_is_not_enrolled(self):
        # hand-written fixtures: the marker names "r"; a second refresh_token key (Go takes the last) or an escaped quote is refused
        enrolled = f'token-sha256 {self.token_digest(self.RO_OK.replace("{}", chr(123) + chr(34) + "refresh_token" + chr(34) + ":" + chr(34) + "r" + chr(34) + chr(125)))} t\n'
        warn = 'WARN read-only not authorized on this machine: owner (drive-pull auth <account>)'
        for case, token in (('a second key', '{"refresh_token":"r","refresh_token":"other"}'),
                            ('an escaped quote', '{"refresh_token":"r\\"x"}')):
            with self.subTest(case):
                got = self.run_block(True, accounts='', ro='owner', ro_conf=self.RO_OK.replace('{}', token), marker_text=enrolled)
                self.assertEqual(got['drive-sync-auth'], warn)
        got = self.run_block(True, accounts='', ro='owner', marker_text=enrolled,
                             ro_conf=self.RO_OK.replace('{}', '{"expiry":"3","refresh_token":"r","access_token":"a9"}'))
        self.assertEqual(got['drive-sync-auth'], 'PASS ')

    def test_a_duplicated_token_is_not_a_token(self):
        two = self.RO_OK + 'token: {"b":2}\n'
        for profile in ('work', 'personal'):
            got = self.run_block(True, profile=profile, accounts='', ro='owner', ro_conf=two)
            self.assertEqual(got['drive-sync-auth'], 'WARN read-only not authorized on this machine: owner (drive-pull auth <account>)')
            self.assertEqual(got['drive-pull-readonly'], f'FAIL {self.NOT_ONLY} make apply CHUNK=drive_sync')
        # a write account with two token lines is not authorized either
        got = self.run_block(True, accounts='owner', ro='', ro_conf='token: {"b":2}\n')
        self.assertEqual(got['drive-sync-auth'], 'WARN not authorized on this machine: owner (drive-sync auth <account>, or make '
                                                 'vault-drive-token on a machine that is)')
        self.assertEqual(self.run_block(True, accounts='owner', ro='', ro_conf='')['drive-sync-auth'], 'PASS ')

    def test_a_setting_outside_the_allowlist_fails_the_pull_check(self):
        for extra in ('env_auth = true\n', 'Service_Account_File: /k.json\n', 'service_account_credentials = {}\n',
                      'token_url = https://x.example/t\n', 'auth_url: https://x.example/a\n', 'root_folder_id = x\n'):
            for profile in ('work', 'personal'):
                with self.subTest(extra=extra, profile=profile):
                    got = self.run_block(True, profile=profile, accounts='', ro='owner', ro_conf=self.RO_OK + extra)
                    self.assertEqual(got['drive-pull-readonly'], f'FAIL {self.NOT_ONLY} make apply CHUNK=drive_sync')
        ok = self.RO_OK + 'client_id = a\nclient_secret = b\nteam_drive = \n'
        self.assertEqual(self.run_block(True, profile='work', accounts='', ro='owner', ro_conf=ok)['drive-pull-readonly'], 'PASS ')

    @unittest.skipIf(os.geteuid() == 0, 'root reads a mode 000 file')
    def test_a_config_that_cannot_be_read_fails_closed(self):
        # awk failing used to read as "no sections" (0 0 0 ...) and the foreign-remote count as 0
        for profile in ('work', 'personal'):
            with self.subTest(profile):
                got = self.run_block(True, profile=profile, accounts='', ro='owner', ro_conf=self.RO_OK, conf_mode=0)
                self.assertTrue(got['drive-pull-readonly'].startswith('FAIL'), got)
                self.assertIn('could not be read', got['drive-pull-readonly'])
                # the -1 that marks an unreadable config is not a count of remotes
                self.assertNotIn('-1 other', got['drive-pull-readonly'])
                self.assertTrue(got['drive-sync-auth'].startswith(('WARN', 'FAIL')), got)
        got = self.run_block(True, profile='work', accounts='', ro='owner', ro_conf=self.RO_OK, conf_mode=0)
        self.assertTrue(got['drive-sync-auth'].startswith('FAIL'), got)
        self.assertIn('could not be read', got['drive-sync-auth'])
        # a link to nowhere is a config that cannot be read, not "no config" (which is a clean machine)
        got = self.run_block(True, profile='work', accounts='', ro='owner', ro_conf=self.RO_OK, conf_mode='dangling')
        self.assertTrue(got['drive-sync-auth'].startswith('FAIL'), got)
        self.assertIn('could not be read', got['drive-sync-auth'])
        self.assertTrue(got['drive-pull-readonly'].startswith('FAIL'), got)

    def test_pull_readonly_rejects_an_account_that_is_both_pushed_and_pulled(self):
        for accounts, ro in (('owner', 'owner'), ('kid-ro', 'kid'), ('partner\nowner', 'owner')):
            with self.subTest(accounts=accounts, ro=ro):
                got = self.run_block(True, accounts=accounts, ro=ro, ro_conf=self.RO_OK.replace('owner', ro))
                self.assertTrue(got['drive-pull-readonly'].startswith(f'FAIL account(s) {ro} in both drive_sync_accounts and '
                                                                      'drive_sync_readonly_accounts'), got)

    def test_work_machine_fails_on_any_drive_remote_that_is_not_a_configured_read_only_one(self):
        work = dict(profile='work', accounts='', ro='owner')
        foreign = ('{}remote(s) in {} besides the read-only ones')
        for case, extra in (('a write remote with a token', '[drive-owner]\ntype = drive\ntoken = {}\n'),
                            ('a write remote without one', '[drive-partner]\ntype = drive\nscope = drive.file\n'),
                            ('an unconfigured -ro one', '[drive-other-ro]\ntype = drive\nscope = drive.readonly\n'),
                            ('an indented header', '  [ drive-owner ]\n'),
                            ('a name that only starts like a -ro one', '[drive-owner-ro-2]\n')):
            for linux in (True, False):
                with self.subTest(case, linux=linux):
                    got = self.run_block(linux, ro_conf=self.RO_OK + extra, **work)
                    self.assertTrue(got['drive-sync-auth'].startswith('FAIL 1 drive-* remote(s) in '), got)
                    self.assertIn('Third-party access', got['drive-sync-auth'])
                    self.assertIn('1 other drive-* remote(s)', got['drive-pull-readonly'])
                    self.assertTrue(got['drive-pull-readonly'].startswith('FAIL'), got)
                    # with no read-only account configured it is the same
                    got = self.run_block(linux, ro_conf=extra, profile='work', accounts='', ro='')
                    self.assertTrue(got['drive-sync-auth'].startswith('FAIL 1 drive-* remote(s)'), got)
                    self.assertTrue(got['drive-pull-readonly'].startswith('FAIL 1 drive-* remote(s)'), got)
        # the configured -ro ones alone, also written with blanks, are fine
        got = self.run_block(True, ro_conf='  [ drive-owner-ro ]  \n  type = drive\n  scope = drive.readonly\n  token = {}\n', **work)
        self.assertEqual((got['drive-sync-auth'], got['drive-pull-readonly']), ('PASS ', 'PASS '))
        # a personal machine's write remotes are expected
        got = self.run_block(True, accounts='owner', ro='kid', ro_conf=self.RO_OK.replace('owner', 'kid'))
        self.assertEqual(got['drive-pull-readonly'], 'PASS ')

    def test_leftover_drive_pull_with_no_read_only_account(self):
        # run_block only deploys drive-pull next to a read-only account: leave one behind with an empty list
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        start = source.index('# Drive sync (docs/drive-sync.md): a token per account')
        end = source.index('unset _drive_accounts', start)
        for profile, state in (('work', 'FAIL'), ('personal', 'WARN')):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as directory:
                home, stubs = Path(directory) / 'home', Path(directory) / 'bin'
                (home / '.local/bin').mkdir(parents=True)
                (home / '.local/bin/drive-pull').write_text('#!/bin/sh\n')
                only_tools(stubs, 'awk', 'sed', 'head', 'id')
                for name in ('systemctl', 'launchctl'):
                    (stubs / name).write_text('#!/bin/sh\nexit 1\n')
                    (stubs / name).chmod(0o755)
                result = subprocess.run([BASH, '-eu', '-o', 'pipefail', '-c',
                    'record() { printf "%s %s %s\\n" "$1" "$2" "${3:-}"; }; IS_LINUX=true CONTAINER= _in_container=false _drive_accounts= '
                    f'_drive_ro_accounts= _drive_conf={home}/none.conf profile={profile};\n' + source[start:end]],
                    env={'PATH': str(stubs), 'HOME': str(home)}, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                got = dict(line.split(' ', 1) for line in result.stdout.splitlines())
                self.assertEqual(got['drive-pull-readonly'], f'{state} ~/.local/bin/drive-pull is left over with no '
                                 'drive_sync_readonly_accounts: make apply CHUNK=drive_sync')

    def test_a_loaded_or_running_push_job_fails_a_work_machine_even_with_no_files(self):
        work = dict(profile='work', accounts='', ro='owner', ro_conf=self.RO_OK)
        for unit in ('drive-sync-push.timer', 'drive-sync-push.service'):
            with self.subTest(unit):
                got = self.run_block(True, systemd=f'is-active:{unit}', **work)
                self.assertTrue(got['drive-sync-push'].startswith('FAIL a personal Drive push job is loaded or running'), got)
                self.assertIn('a push job is loaded or running on a work machine', got['drive-pull-readonly'])
                self.assertTrue(got['drive-pull-readonly'].startswith('FAIL'))
        loaded = 'gui/501/com.laptop-setup.drive-sync-push = {\n\tstate = running\n'
        got = self.run_block(False, job=loaded, **work)  # launchd has it, there is no plist
        self.assertTrue(got['drive-sync-push'].startswith('FAIL a personal Drive push job is loaded or running'), got)
        self.assertTrue(got['drive-pull-readonly'].startswith('FAIL a push job is loaded or running'), got)
        got = self.run_block(False, profile='work', accounts='', job=loaded)  # no read-only account either
        self.assertTrue(got['drive-sync-push'].startswith('FAIL'), got)
        # a oneshot service that is starting, and a manager that cannot be asked, are no proof that nothing runs
        for state in ('activating', 'error'):
            for unit in ('drive-sync-push.timer', 'drive-sync-push.service'):
                with self.subTest(state, unit=unit):
                    got = self.run_block(True, systemd=f'{state}:{unit}', **work)
                    self.assertTrue(got['drive-sync-push'].startswith('FAIL a personal Drive push job is loaded or running'), got)
                    self.assertTrue(got['drive-pull-readonly'].startswith('FAIL a push job is loaded or running'), got)
        # a failed unit is not running, nor is an inactive or missing one
        got = self.run_block(True, systemd='is-failed:drive-sync-push.service', **work)
        self.assertEqual(got['drive-sync-push'], 'PASS not applicable (work machine)')
        # No GUI domain (112), no service in the user domain (113). A query error proves neither.
        self.assertEqual(self.run_block(False, job='absent', **work)['drive-sync-push'], 'PASS not applicable (work machine)')
        got = self.run_block(False, job='error', **work)
        self.assertTrue(got['drive-sync-push'].startswith('FAIL a personal Drive push job is loaded or running'), got)
        self.assertTrue(got['drive-pull-readonly'].startswith('FAIL a push job is loaded or running'), got)
        self.assertEqual(self.run_block(False, **work)['drive-sync-push'], 'PASS not applicable (work machine)')
        # a personal machine's own job is expected
        self.assertEqual(self.run_block(True, systemd='is-active:drive-sync-push.timer is-enabled:drive-sync-push.timer')
                         ['drive-sync-push'], 'PASS ')

    def test_a_container_with_no_user_manager_has_no_push_job_but_a_real_machine_fails_closed(self):
        work = dict(profile='work', accounts='', ro='owner', ro_conf=self.RO_OK)
        silent = 'error:drive-sync-push.timer error:drive-sync-push.service'  # systemctl --user cannot reach a manager
        # a positively detected container (CI's Molecule): nothing to ask means nothing loaded
        got = self.run_block(True, systemd=silent, in_container=True, **work)
        self.assertEqual(got['drive-sync-push'], 'PASS not applicable (work machine)')
        self.assertEqual(got['drive-pull-readonly'], 'PASS ')
        # ... but a manager that answers still counts, and so does a deployed unit file or command
        for state in ('activating', 'is-active'):
            got = self.run_block(True, systemd=f'{state}:drive-sync-push.timer', in_container=True, **work)
            self.assertTrue(got['drive-sync-push'].startswith('FAIL a personal Drive push job is loaded'), got)
        got = self.run_block(True, systemd=silent + ' unitfile', in_container=True, **work)
        self.assertEqual(got['drive-pull-readonly'][:4], 'FAIL', got)
        self.assertIn('a push job exists on a work machine', got['drive-pull-readonly'])
        got = self.run_block(True, systemd=silent, command=True, in_container=True, **work)
        self.assertTrue(got['drive-sync-push'].startswith('WARN leftover'), got)
        # a deployed unit (timer or service) fails a work machine with no read-only account too: in a container, or a toolbox on
        # a work host, an empty systemctl answer counts as inactive, so the file is what is left to see
        none = dict(profile='work', accounts='')
        for flag in ('unitfile', 'servicefile'):
            with self.subTest(flag):
                for in_container in (True, False):
                    got = self.run_block(True, systemd=f'{silent} {flag}', in_container=in_container, **none)
                    self.assertTrue(got['drive-sync-push'].startswith('FAIL'), got)
                    if in_container:
                        self.assertIn('unit is deployed on a work machine', got['drive-sync-push'])
                got = self.run_block(True, systemd=f'{silent} {flag}', in_container=True, ro='owner', ro_conf=self.RO_OK, **none)
                self.assertIn('a push job exists on a work machine', got['drive-pull-readonly'])
                # a --container run is host-only: the checks leave it alone
                got = self.run_block(True, systemd=f'{silent} {flag}', container='dev', in_container=True, **none)
                self.assertEqual(got['drive-sync-push'], 'PASS not applicable (work machine)')
        # a Linux unit file left in a home moved to a Mac is nothing launchd runs
        for flag in ('unitfile', 'servicefile'):
            got = self.run_block(False, systemd=f'{silent} {flag}', **none)
            self.assertEqual(got['drive-sync-push'], 'PASS not applicable (work machine)', got)
        self.assertEqual(self.run_block(True, systemd=silent, in_container=True, **none)['drive-sync-push'],
                         'PASS not applicable (work machine)')
        # a personal machine deploys the unit on purpose
        self.assertEqual(self.run_block(True, systemd='unitfile is-enabled:drive-sync-push.timer', profile='personal')
                         ['drive-sync-push'], 'PASS ')
        # no container detected: the same silence fails, as before
        got = self.run_block(True, systemd=silent, **work)
        self.assertTrue(got['drive-sync-push'].startswith('FAIL a personal Drive push job is loaded'), got)
        self.assertTrue(got['drive-pull-readonly'].startswith('FAIL a push job is loaded'), got)
        # the detection runs before the Drive checks and is the one the later checks use
        src = (ROOT / 'scripts/smoke-test.sh').read_text()
        self.assertLess(src.index('\n_in_container=false\n'), src.index('# Drive sync (docs/drive-sync.md): a token per account'))
        self.assertEqual(src.count('_in_container=false'), 1)
        # plain systemd-detect-virt answers for a VM too (a laptop under a hypervisor is not a container)
        block = src[src.index('\n_in_container=false\n'):]
        block = block[:block.index('\nfi\n')]
        self.assertIn('&& systemd-detect-virt --container --quiet', block)
        self.assertEqual(re.findall(r'systemd-detect-virt(?! --container --quiet)', block).count('systemd-detect-virt'), 1)  # only `command -v`

    def test_the_config_is_read_from_drive_sync_config(self):
        work = dict(profile='work', accounts='', ro='owner')
        elsewhere = '.config/other/rclone.conf'
        got = self.run_block(True, ro_conf=self.RO_OK, conf=elsewhere, **work)
        self.assertEqual((got['drive-sync-auth'], got['drive-pull-readonly']), ('PASS ', 'PASS '))
        got = self.run_block(True, ro_conf=self.RO_OK + '[drive-owner]\ntype = drive\n', conf=elsewhere, **work)
        self.assertTrue(got['drive-sync-auth'].startswith('FAIL'), got)
        src = (ROOT / 'scripts/smoke-test.sh').read_text()
        self.assertNotIn('"$HOME/.config/rclone/drive-sync.conf" 2>/dev/null', src)  # no hard-coded path left in the checks

    def test_drive_sync_config_resolves_like_the_role_default_or_the_config_yml_value(self):
        source = (ROOT / 'scripts/smoke-test.sh').read_text()
        readers = source[source.index('# Fresh checkouts have no machine-specific config'):source.index('\nprofile="work"\n') + 1]
        snippet = source[source.index('_drive_conf=$(_cfg_value drive_sync_config)'):]
        snippet = snippet[:snippet.index('esac\n') + 5]
        for text, want in (('', '$HOME/.config/rclone/drive-sync.conf'),
                           ('drive_sync_config: /home/x/.config/rclone/other.conf\n', '/home/x/.config/rclone/other.conf'),
                           ('drive_sync_config: ~/rc/d.conf\n', '$HOME/rc/d.conf'), ('drive_sync_config: rel/d.conf\n',
                                                                                    '$HOME/.config/rclone/drive-sync.conf')):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as directory:
                d = Path(directory)
                (d / 'scripts').mkdir()
                (d / 'tmp').mkdir()
                (d / 'config.yml').write_text(text)
                result = subprocess.run([BASH, '-euo', 'pipefail', '-c', f'PROFILE_OVERRIDE=; SCRIPT_DIR={d}/scripts\n' + readers
                                         + snippet + 'echo "$_drive_conf"'], env=dict(os.environ, HOME='/home/h', TMPDIR=str(d / 'tmp')),
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), want.replace('$HOME', '/home/h'))

    def test_pull_readonly_check_sees_duplicates_and_blanks(self):
        work = dict(profile='work', accounts='', ro='owner')
        got = self.run_block(True, ro_conf=self.RO_OK + self.RO_OK, **work)
        self.assertEqual(got['drive-pull-readonly'], 'FAIL drive-owner-ro is in the config more than once; make apply CHUNK=drive_sync')
        got = self.run_block(True, ro_conf='  [drive-owner-ro]\n  type = drive\n   scope = drive\n  token = {}\n', **work)
        self.assertEqual(got['drive-pull-readonly'], f'FAIL {self.NOT_ONLY} make apply CHUNK=drive_sync')
        got = self.run_block(True, ro_conf='  [drive-owner-ro]\n  type = drive\n  scope =  drive.readonly  \n  token = {}\n', **work)
        self.assertEqual(got['drive-pull-readonly'], 'PASS ')

    def test_pull_readonly_fails_on_a_work_machine_that_still_pushes(self):
        work = dict(profile='work', accounts='', ro='owner', ro_conf=self.RO_OK)
        push = 'FAIL a push job exists on a work machine; make apply CHUNK=drive_sync'
        self.assertEqual(self.run_block(True, systemd='is-enabled:drive-sync-push.timer', **work)['drive-pull-readonly'], push)
        self.assertEqual(self.run_block(True, systemd='unitfile', **work)['drive-pull-readonly'], push)
        self.assertEqual(self.run_block(False, job='plist', **work)['drive-pull-readonly'], push)
        self.assertEqual(self.run_block(True, command=True, **work)['drive-pull-readonly'],
                         'FAIL the drive-sync command exists on a work machine; make apply CHUNK=drive_sync')
        # the push leftovers are the personal machines' business: their push job is expected there
        got = self.run_block(True, systemd='is-enabled:drive-sync-push.timer', command=True, accounts='owner', ro='kid',
                             ro_conf=self.RO_OK.replace('owner', 'kid'))
        self.assertEqual(got['drive-pull-readonly'], 'PASS ')
        # a work machine that also lacks drive-pull lists both
        got = self.run_block(True, command=True, pull=False, **work)['drive-pull-readonly']
        self.assertEqual(got, 'FAIL the drive-sync command exists on a work machine; ~/.local/bin/drive-pull is missing; '
                         'make apply CHUNK=drive_sync')
        self.assertEqual(self.run_block(True, container='dev', **work)['drive-pull-readonly'], 'SKIP host only')

    def test_no_accounts_and_containers(self):
        self.assertEqual(self.run_block(False, accounts='')['drive-sync-push'], 'PASS not applicable (no drive_sync_accounts)')
        self.assertTrue(self.run_block(False, accounts='', job='plist')['drive-sync-push'].startswith('WARN'))
        self.assertEqual(self.run_block(True, container='dev')['drive-sync-push'], 'SKIP host only')


class ConfigReaderTests(unittest.TestCase):
    """The config.yml readers at the top of smoke-test.sh (the cleaned copy, _cfg_value, _cfg_list and the on/off
    toggles) read what Ansible reads: YAML, the last of a duplicated key, and Ansible's own `bool` filter."""

    SOURCE = (ROOT / 'scripts/smoke-test.sh').read_text()
    BLOCK = SOURCE[SOURCE.index('# Fresh checkouts have no machine-specific config'):
                   SOURCE.index('unset _cfg_tmp\n') + len('unset _cfg_tmp\n')]
    READERS = SOURCE[SOURCE.index('# Fresh checkouts have no machine-specific config'):
                     SOURCE.index('\nprofile="work"\n') + 1]
    BASH = '/bin/bash' if Path('/bin/bash').exists() else BASH  # macOS: bash 3.2
    # grep -qiE '^key:...(true|yes|on|1)...' "$_cfg" ... && _var=value, the toggle readers
    TOGGLE = re.compile(r"""grep -qiE '\^\(?([a-z0-9_|]+)\)?:\[\[:space:\]\]\*\["'"'"'\]\?\("""
                        r"""((?:true\|yes\|on\|1)|(?:false\|no\|off(?:\|n)?\|0))\)[^\n]*?(?:\\\n\s*)?&& (_\w+)=(true|false)""")
    # playbook defaults that are not a literal, and why the shell default is right
    NON_LITERAL_DEFAULTS = {
        'desktop_macos_remote_login': 'follows desktop_macos_always_on, which the shell starts from as well',
        'claude_personal2_instance_enabled': 'follows profile, which the shell applies right after the config block',
    }

    def test_setuid_scan_toggle_defaults_on_and_reads_explicit_off(self):
        for config, expected in (('', 'true'), ('system_setuid_scan_enabled: false\n', 'false'),
                                 ('system_setuid_scan_enabled: true\n', 'true')):
            with self.subTest(config=config), tempfile.TemporaryDirectory() as directory:
                self.assertEqual(self.run_block(directory, config,
                    self.BLOCK + '\nprintf "%s" "${_setuid_scan_enabled-true}"'), expected)

    class Loader(yaml.SafeLoader):
        """PyYAML plus the tags Ansible reads: !unsafe on scalars and lists, !vault."""

    Loader.add_constructor('!unsafe', lambda loader, node: loader.construct_sequence(node)
                           if isinstance(node, yaml.SequenceNode) else loader.construct_scalar(node))
    Loader.add_constructor('!vault', lambda loader, node: None)

    @staticmethod
    def ansible_bool(value):
        """Ansible's own `bool` filter, without its deprecation warning for values outside its set."""
        from unittest import mock
        from ansible.plugins.filter import core
        with mock.patch.object(core.display, 'deprecated'):
            return core.to_bool(value)

    def toggles(self):
        """{var: [(keys, fires_on_true, value)]} for each toggle reader; every grep -qiE on "$_cfg" must parse."""
        found = self.TOGGLE.findall(self.SOURCE)
        self.assertEqual(len(found), len(re.findall(r'grep -qiE .*"\$_cfg"', self.SOURCE)))
        result = {}
        for keys, spellings, var, value in found:
            result.setdefault(var, []).append((keys.split('|'), spellings.startswith('true'), value))
        return result

    def expected(self, lines, data):
        """The shell value Ansible's reading of data implies: a reader fires when `bool` of any of its keys is on its
        side; when none fires the variable keeps its start value, the opposite of what the reader sets."""
        for keys, on_true, value in lines:
            if any(key in data and self.ansible_bool(data[key]) == on_true for key in keys):
                return value
        return 'false' if lines[0][2] == 'true' else 'true'

    def run_block(self, directory, text, script, awk=None):
        d = Path(directory)
        (d / 'scripts').mkdir(exist_ok=True)
        (d / 'tmp').mkdir(exist_ok=True)
        if text is None:
            (d / 'config.yml').unlink(missing_ok=True)
        else:
            (d / 'config.yml').write_bytes(text.encode())
        path = os.environ['PATH'] if awk is None else f'{awk}:{os.environ["PATH"]}'
        result = subprocess.run([self.BASH, '-euo', 'pipefail', '-c', f'PROFILE_OVERRIDE=; SCRIPT_DIR={d}/scripts\n'
                                 + script], env=dict(os.environ, HOME=directory, TMPDIR=str(d / 'tmp'), PATH=path),
                                capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stderr), (0, ''), text)
        self.assertEqual(list((d / 'tmp').iterdir()), [])
        return result.stdout

    def test_desktop_mac_models_absent_empty_or_set(self):
        """An absent desktop_macos_desktop_models is the role default; [] stays empty, as in the role."""
        role = yaml.safe_load((ROOT / 'roles/desktop/defaults/main.yml').read_text())['desktop_macos_desktop_models']
        show = 'printf "[%s]" "$_macos_desktop_models"'
        cases = [(None, '\n'.join(role)), ('profile: work\n', '\n'.join(role)),
                 ('desktop_macos_desktop_models: []\n', ''),
                 ("desktop_macos_desktop_models: ['Mac mini']\n", 'Mac mini'),
                 ('desktop_macos_desktop_models:\n  - Mac mini\n  - iMac\n', 'Mac mini\niMac')]
        for text, want in cases:
            with self.subTest(config=text), tempfile.TemporaryDirectory() as directory:
                self.assertEqual(self.run_block(directory, text, self.BLOCK + show), f'[{want}]')

    KEYS = ('profile', 'claude_default_config_dir', 'acli_site', 'system_kernel_lockdown', 'desktop_sway_trackpoint_id',
            'claude_extra_config_dirs', 'drive_sync_accounts', 'rollout_enable')
    CASES = [
        '',
        'profile: personal\nclaude_default_config_dir: ~/.claude\n',
        'profile: "personal"  # me\n', "profile: !unsafe 'personal'\n",
        'profile: personal\r\nacli_site: "x"\r\nclaude_extra_config_dirs: [/h/.claude-a, /h/.claude-b]\r\n',
        '﻿profile: personal\nacli_site: x\n',
        'profile_x: personal\nclaude_default_config_dir_old: /evil\n',
        'outer:\n  profile: personal\n',
        'desc: |\n  profile: personal\nacli_site: x\n',
        "claude_default_config_dir: '/home/u/.claude x' # c\n",
        'claude_default_config_dir: "/home/u/a #b"\n',
        'claude_default_config_dir: /home/u/a#b # c\n',
        "claude_default_config_dir: 'it''s'\n",
        'claude_default_config_dir: "say \\"hi\\" \\\\ there"\n',
        "claude_default_config_dir: '$(touch /tmp/pwn)`id`;x'\n",
        'claude_default_config_dir: /a\nclaude_default_config_dir: /b\n',
        'claude_default_config_dir: /a\nother: 1\nclaude_default_config_dir: /b\nclaude_extra_config_dirs:\n  - /x\n'
        'claude_extra_config_dirs: [/y]\n',
        'claude_default_config_dir: ~\nacli_site: null\nsystem_kernel_lockdown: ~\n',
        "claude_default_config_dir: ''\nacli_site:\nsystem_kernel_lockdown: ''\n",
        'system_kernel_lockdown: "confidentiality"  # c\n',
        "desktop_sway_trackpoint_id: '2:10:TPPS/2_Elan_TrackPoint' # c\n",
        'desktop_sway_trackpoint_id: "1:2:Name: with colon"\n',
        'desktop_sway_trackpoint_id: 2:10:TPPS/2 Elan TrackPoint\n',
        'claude_extra_config_dirs: ["/h/.claude-a", \'/h/.claude-b\'] # c\n',
        'claude_extra_config_dirs: [/h/.claude-a,\n  /h/.claude-b]\n',
        'claude_extra_config_dirs: [\n  /h/.claude-a,  # one\n  "/h/.claude, b",\n]\nother: [x]\n',
        'claude_extra_config_dirs:\n  [/h/.claude-a]\nother:\n  - x\n',
        'claude_extra_config_dirs:\n  - /h/.claude-a  # c\n  # - /h/.claude-x\n  - "/h/.claude-b"\nother: 1\n',
        'claude_extra_config_dirs:\n- /h/.claude-a\nnext_key:\n  - /h/.claude-z\n',
        'claude_extra_config_dirs:\n  - /h/.claude-a\n\n  - /h/.claude-b\n',
        'claude_extra_config_dirs:\n  - /h/.claude-a\nfoo:\n  bar:\n  - /h/.claude-z\n',
        'claude_extra_config_dirs: []\ndrive_sync_accounts:\n',
        'claude_extra_config_dirs: ["$(id)", "a b", "*"]\n',
        "claude_extra_config_dirs: !unsafe ['/h/.claude-a', /h/.claude-b]\n",
        'drive_sync_accounts: !unsafe  # tagged\n  - me\n  - work\n',
        'drive_sync_accounts:\n  - me\n  - work # c\ndrive_sync_host: h1\n',
        'drive_sync_accounts: [me,\n   work]\r\nprofile: personal\r\n',
        'drive_sync_accounts:\n\n# accounts\n  - me\n',
        'rollout_enable: all\n', "rollout_enable: 'all'  # every chunk\n",
        'rollout_enable: [packages, "chrome"]\n', 'rollout_enable:\n  - packages\n  - desktop\nother: [chrome]\n',
    ]

    def test_value_and_list_readers_match_yaml(self):
        probe = ('for k in ' + ' '.join(self.KEYS) + '; do printf "%s\\n" "$(_cfg_value "$k")";'
                 ' printf "%s\\037\\n" "$(_cfg_list "$k" | tr "\\n" "\\036")"; done')
        with tempfile.TemporaryDirectory() as directory:
            awks = [None]
            if shutil.which('gawk'):  # also under POSIX awk rules: macOS has BSD awk, without gawk extensions
                posix = Path(directory) / 'posix'
                posix.mkdir()
                (posix / 'awk').write_text(f'#!/bin/sh\nexec {shutil.which("gawk")} --posix "$@"\n')
                (posix / 'awk').chmod(0o755)
                awks.append(posix)
            for text in self.CASES:
                data = yaml.load(text, Loader=self.Loader) or {}
                for awk in awks:
                    lines = self.run_block(directory, text, self.READERS + probe, awk).split('\n')
                    for i, key in enumerate(self.KEYS):
                        value, items = lines[2 * i:2 * i + 2]
                        want = data.get(key)
                        with self.subTest(config=text, key=key, awk=str(awk)):
                            if want is None or isinstance(want, str):
                                self.assertEqual(value, want or '')
                            if want is None or isinstance(want, (str, list)):
                                want = [want] if isinstance(want, str) else want or []
                                self.assertEqual([i for i in items.rstrip('\037').split('\036') if i],
                                                 [str(v) for v in want if v not in (None, '')])

    def test_toggles_match_the_bool_filter(self):
        toggles = self.toggles()
        keys = sorted({key for lines in toggles.values() for keys, _, _ in lines for key in keys})
        show = ''.join(f'printf "%s\\n" "${var}"; ' for var in toggles)
        with tempfile.TemporaryDirectory() as directory:
            for spelling in ('true', 'True', 'TRUE', 'yes', 'Yes', 'ON', 'on', '1', '"true"', "'yes'", '"On"', "'1'",
                             'true  # c', 'false', 'False', 'NO', 'no', 'Off', '0', '"false"', "'no'", '"0"',
                             "!unsafe 'off'", 'off # c'):
                text = ''.join(f'{key}: {spelling}\n' for key in keys)
                data = yaml.load(text, Loader=self.Loader)
                other = 'off' if self.ansible_bool(data[keys[0]]) else 'on'
                for config in (text, ''.join(f'{key}: {other}\n' for key in keys) + text):  # the last key wins
                    got = self.run_block(directory, config, self.BLOCK + show).split('\n')
                    for i, (var, lines) in enumerate(toggles.items()):
                        with self.subTest(config=config, var=var):
                            self.assertEqual(got[i], self.expected(lines, data))

    def test_toggle_defaults_match_the_playbook(self):
        """With no config.yml each toggle reads as the playbook's default would: default.config.yml, group_vars/all
        and role defaults (every copy must agree), so an inverted shell default fails here."""
        import glob
        defined = {}
        files = (sorted(glob.glob(str(ROOT / 'roles/*/defaults/main.yml'))) + [str(ROOT / 'default.config.yml')]
                 + sorted(f for f in glob.glob(str(ROOT / 'group_vars/all/*.yml')) if not f.endswith('vault.yml')))
        for name in files:
            for key, value in (yaml.load(Path(name).read_text(), Loader=self.Loader) or {}).items():
                defined.setdefault(key, []).append((Path(name).relative_to(ROOT), value))
        toggles = self.toggles()
        with tempfile.TemporaryDirectory() as directory:
            got = self.run_block(directory, None, self.BLOCK + ''.join(f'printf "%s\\n" "${v}"; ' for v in toggles))
        for (var, lines), value in zip(toggles.items(), got.split('\n')):
            for keys, _, _ in lines:
                for key in keys:
                    with self.subTest(var=var, key=key):
                        self.assertIn(key, defined, 'no role default, group_vars or default.config.yml value')
                        if key in self.NON_LITERAL_DEFAULTS:  # must really be non-literal, or it belongs in the check
                            self.assertTrue(all('{{' in str(v) for _, v in defined[key]))
                            continue
                        for name, default in defined[key]:
                            self.assertNotIn('{{', str(default), f'{name}: list {key} in NON_LITERAL_DEFAULTS')
                            self.assertEqual(value, self.expected([(keys, on, v) for keys, on, v in lines
                                                                   if key in keys], {key: default}),
                                             f'{name}: {key}: {default!r}')

    def test_yes_no_options_read_as_the_templates_write_them(self):
        """98-llmnr.conf and the sshd drop-in write a boolean (an unquoted yes/no/on/off in config.yml) as yes or no,
        and LLMNR/MulticastDNS in lowercase; smoke must expect the same words, and the role default when absent."""
        keys = {'system_resolved_llmnr': ('_llmnr_exp', ['yes', 'no', 'resolve']),
                'system_resolved_multicast_dns': ('_mdns_exp', ['yes', 'no', 'resolve']),
                'system_ssh_allow_agent_forwarding': ('_agent_fwd', ['yes', 'no'])}
        words = {'true': 'yes', 'yes': 'yes', 'on': 'yes', '1': 'yes', 'false': 'no', 'no': 'no', 'off': 'no', '0': 'no'}

        def expected(value, allowed):
            if value is None:
                return 'no'  # absent: the role default
            if isinstance(value, bool):
                return 'yes' if value else 'no'
            word = words.get(str(value).lower(), str(value).lower())
            return word if word in allowed else 'no'

        show = ''.join(f'printf "%s\\n" "${var}"; ' for var, _ in keys.values())
        with tempfile.TemporaryDirectory() as directory:
            for spelling in (None, 'yes', 'no', 'True', 'FALSE', 'On', 'off', '1', '0', '"YES"', "'No'", "'on'",
                             'resolve', "'Resolve'", 'RESOLVE  # c', "!unsafe 'resolve'", 'maybe', '"True "'):
                text = None if spelling is None else ''.join(f'{key}: {spelling}\n' for key in keys)
                data = yaml.load(text or '', Loader=self.Loader) or {}
                got = self.run_block(directory, text, self.BLOCK + show).split('\n')
                for i, (key, (var, allowed)) in enumerate(keys.items()):
                    with self.subTest(spelling=spelling, key=key):
                        self.assertEqual(got[i], expected(data.get(key), allowed))


@unittest.skipIf(platform.system() == 'Darwin', 'the Linux desktop_environment values')
class PreflightConfigTagTests(unittest.TestCase):
    """preflight.sh reads config.yml as text: every YAML form the play accepts, !unsafe-tagged values included, must be
    read the same way. curl, sudo and ykman are stubbed so the runs are fast and never touch the network."""

    def checks(self, config):
        with tempfile.TemporaryDirectory() as tmp:
            stubs = Path(tmp) / 'stubs'
            stubs.mkdir()
            for tool in ('curl', 'sudo', 'ykman'):
                (stubs / tool).write_text('#!/bin/sh\nexit 1\n')
                (stubs / tool).chmod(0o755)
            (Path(tmp) / 'scripts').mkdir()
            script = Path(tmp) / 'scripts/preflight.sh'
            script.write_bytes((Path(__file__).resolve().parent / 'preflight.sh').read_bytes())
            runpy.run_path(str(ROOT / 'scripts/vault-test-fixture.py'))['fixture_vault'](
                Path(tmp), 'secrets/vault.yml')
            (Path(tmp) / 'config.yml').write_text(config + '\n')
            result = subprocess.run(['bash', str(script), '--json'], capture_output=True, text=True, timeout=120,
                                    env=dict(os.environ, PATH=f"{stubs}:{os.environ['PATH']}"))
            try:
                data = json.loads(result.stdout)
            except ValueError:
                self.fail(f'preflight.sh --json printed no JSON: {result.stdout[-300:]} {result.stderr[-300:]}')
            return data['profile'], {c['name']: c['status'] for c in data['checks']}

    def test_desktop_environment_plain_quoted_and_tagged_pass(self):
        for line in ('desktop_environment: sway', 'desktop_environment: "i3"', "desktop_environment: 'gnome'",
                     "desktop_environment: !unsafe 'sway'", 'desktop_environment: !unsafe gnome  # note'):
            with self.subTest(line=line):
                self.assertEqual(self.checks(line)[1]['config_yml'], 'pass')

    def test_desktop_environment_other_values_fail(self):
        for line in ('desktop_environment: kde', 'desktop_environment: !unsafe swayfx', 'desktop_environment: CHANGE_ME'):
            with self.subTest(line=line):
                self.assertEqual(self.checks(line)[1]['config_yml'], 'fail')

    def test_tagged_profile_is_read(self):
        for line, profile in (('profile: !unsafe personal', 'personal'), ("profile: !unsafe 'work'", 'work')):
            with self.subTest(line=line):
                got_profile, checks = self.checks(line)
                self.assertEqual((got_profile, checks['config_profile']), (profile, 'pass'))

    def test_tagged_sway_hidpi_scale_is_read(self):
        sway = "desktop_environment: !unsafe 'sway'\n"
        self.assertEqual(self.checks(sway + "desktop_sway_hidpi_scale: !unsafe '1.0'")[1]['config_sway_hidpi'], 'warn')
        self.assertEqual(self.checks(sway + "desktop_sway_hidpi_scale: !unsafe '1.5'")[1]['config_sway_hidpi'], 'pass')

    def test_tagged_trackpoint_id_is_checked_by_its_value(self):
        self.assertEqual(self.checks("desktop_sway_trackpoint_id: !unsafe '2:10:TPPS/2 Elan TrackPoint'")[1]
                         ['config_trackpoint_id'], 'pass')
        self.assertEqual(self.checks("desktop_sway_trackpoint_id: !unsafe 'x;y'")[1]['config_trackpoint_id'], 'fail')

if __name__ == '__main__':
    unittest.main()
