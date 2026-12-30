#!/usr/bin/env python3
"""agent-cred: secrets reach a command's environment, never its output, argv or the keyring helper's argv."""
import base64
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'roles/claude/files/agent-cred.py'
DEPLOY = ROOT / 'roles/claude/tasks/agent_cred.yml'

_spec = importlib.util.spec_from_file_location('agent_cred', SCRIPT)
agent_cred = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(agent_cred)

PASSWORD = 'Sw!mm1ng&Lanes+42'
USER = 'daniel.example'
TOKEN = 'tok-0.abcdefghijkl:mnop'

FAKE_BWS = """#!/bin/sh
# logs argv and whether the token arrived by environment; serves secrets from $FAKE_SECRETS
echo "$@" >> "$FAKE_LOG"
[ -n "$BWS_ACCESS_TOKEN" ] && echo "env-token:$BWS_ACCESS_TOKEN" >> "$FAKE_LOG"
echo "home:$HOME" >> "$FAKE_LOG"
[ "$FAKE_BWS_FAIL" = 1 ] && { echo "boom $*" >&2; exit 9; }
case "$1 $2" in
  "secret list") cat "$FAKE_SECRETS" ;;
  *) exit 1 ;;
esac
"""

FAKE_KEYRING = """#!/bin/sh
# stands in for /usr/bin/security (mac) and secret-tool (linux)
echo "$@" >> "$FAKE_LOG"
[ -f "$FAKE_LOCKED" ] && [ "$1" != --user ] && exit 36
case "$1" in
  --user) case "$*" in *GetAll*) ;; *) exit 9 ;; esac
    [ -f "$FAKE_LOCKED" ] && echo 'a{sv} 1 "Locked" b true' || echo 'a{sv} 1 "Locked" b false'; exit 0 ;;
  show-keychain-info) exit 0 ;;
  find-generic-password) [ -f "$FAKE_TOKEN" ] && { cat "$FAKE_TOKEN"; exit 0; }; exit 44 ;;
  lookup) [ -f "$FAKE_TOKEN" ] && { cat "$FAKE_TOKEN"; exit 0; }; exit 1 ;;
  -i) cat >> "$FAKE_STDIN"; exit 0 ;;
  store) cat >> "$FAKE_STDIN"; exit 0 ;;
esac
exit 1
"""


class AgentCredTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.log = t / 'log'
        self.log.write_text('')
        self.secrets = t / 'secrets.json'
        self.set_secrets({'gym': json.dumps({'url': 'https://gym.example', 'username': USER, 'password': PASSWORD})})
        for name, body in (('bws', FAKE_BWS), ('keyring', FAKE_KEYRING)):
            p = t / name
            p.write_text(body)
            p.chmod(0o755)
        self.token = t / 'token'
        self.token.write_text(TOKEN + '\n')
        self.locked = t / 'locked'
        self.stdin_log = t / 'stdin'
        self.env = {
            'PATH': os.environ['PATH'], 'AGENT_CRED_TEST': '1', 'AGENT_CRED_BWS': str(t / 'bws'),
            'AGENT_CRED_SECURITY': str(t / 'keyring'), 'AGENT_CRED_SECRET_TOOL': str(t / 'keyring'), 'AGENT_CRED_BUSCTL': str(t / 'keyring'),
            'FAKE_LOG': str(self.log), 'FAKE_SECRETS': str(self.secrets), 'FAKE_TOKEN': str(self.token),
            'FAKE_LOCKED': str(self.locked), 'FAKE_STDIN': str(self.stdin_log),
        }

    def tearDown(self):
        self.tmp.cleanup()

    def set_secrets(self, mapping):
        self.secrets.write_text(json.dumps([{'key': k, 'value': v} for k, v in mapping.items()]))

    def run_cli(self, *args, env=None, stdin=subprocess.DEVNULL):
        e = dict(self.env)
        e.update(env or {})
        return subprocess.run([sys.executable, '-I', str(SCRIPT), *args], env=e, capture_output=True, text=True,
                              stdin=stdin, timeout=60)

    def child(self, code, *envspec):
        args = ['run']
        for s in envspec or ('GYM_PASS=gym',):
            args += ['--env', s]
        return self.run_cli(*args, '--', sys.executable, '-c', code)

    # --- the point of the tool ---
    def test_child_gets_the_secret_and_the_output_does_not(self):
        r = self.child('import os,sys; print(os.environ["GYM_PASS"]); print(os.environ["GYM_PASS"], file=sys.stderr)')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(PASSWORD, r.stdout + r.stderr)
        self.assertIn('[REDACTED:gym.password]', r.stdout)
        self.assertIn('[REDACTED:gym.password]', r.stderr)

    def test_child_really_receives_the_value(self):
        r = self.child('import os,sys; sys.exit(0 if os.environ["GYM_PASS"] == %r else 7)' % PASSWORD)
        self.assertEqual(r.returncode, 0)

    def test_fields_and_url_not_redacted(self):
        r = self.child('import os; print(os.environ["U"], os.environ["L"])', 'U=gym.username', 'L=gym.url')
        self.assertIn('[REDACTED:gym.username]', r.stdout)
        self.assertIn('https://gym.example', r.stdout)

    def test_form_split_across_writes(self):
        self.set_secrets({'gym': json.dumps({'password': 'Blue Fern+43'})})
        r = self.child('import os,time,urllib.parse\n'
                       'f=urllib.parse.urlencode({"password":os.environ["GYM_PASS"]})\n'
                       'print(f[:-4], end="", flush=True); time.sleep(.05); print(f[-4:])')
        self.assertEqual(r.stdout.strip(), 'password=[REDACTED:gym.password]')

    def test_encoded_forms_are_redacted(self):
        forms = [base64.b64encode(PASSWORD.encode()).decode(), urllib.parse.quote(PASSWORD, safe=''),
                 json.dumps(PASSWORD)[1:-1], base64.urlsafe_b64encode(PASSWORD.encode()).decode()]
        for f in forms:
            r = self.child('print(%r)' % f)
            self.assertNotIn(f, r.stdout, f)

    def test_form_encoded_password_is_redacted_across_split_reads(self):
        secret = 'Fake Pass+Word#23'
        encoded = urllib.parse.quote_plus(secret)
        self.assertEqual(encoded, 'Fake+Pass%2BWord%2323')
        red = agent_cred.Redactor({'fake.password': secret})
        output = b''.join(red.feed(encoded[i:i + 3].encode()) for i in range(0, len(encoded), 3)) + red.finish()
        self.assertNotIn(b'Fake+Pass%2BWord%2323', output)
        mixed = 'Fake+Pass%2bWord%2323'
        red = agent_cred.Redactor({'fake.password': secret})
        output = b''.join(red.feed(mixed[i:i + 2].encode()) for i in range(0, len(mixed), 2)) + red.finish()
        self.assertNotIn(mixed.encode(), output)
        self.assertIn(b'[REDACTED:fake.password]', output)

    def test_secret_split_across_writes_is_redacted(self):
        code = ('import os,sys,time\np=os.environ["GYM_PASS"]\n'
                'for i in range(0,len(p),3):\n sys.stdout.write(p[i:i+3]); sys.stdout.flush(); time.sleep(0.02)\n')
        r = self.child(code)
        self.assertNotIn(PASSWORD, r.stdout)
        self.assertNotIn(PASSWORD[:6], r.stdout)
        self.assertIn('[REDACTED', r.stdout)

    def test_exit_code_passes_through(self):
        self.assertEqual(self.child('import sys; sys.exit(5)').returncode, 5)

    def test_child_environment_is_clean(self):
        r = self.run_cli('run', '--env', 'GYM_PASS=gym', '--', sys.executable, '-c',
                         'import os; print(sorted(k for k in os.environ if k.startswith(("BWS_","AGENT_CRED"))))',
                         env={'BWS_ACCESS_TOKEN': 'leaky'})
        self.assertEqual(r.stdout.strip(), '[]')

    # --- the token never reaches argv or disk ---
    def test_token_only_in_environment_and_state_in_throwaway_home(self):
        self.child('pass')
        log = self.log.read_text()
        argv_lines = [l for l in log.splitlines() if not l.startswith(('env-token:', 'home:'))]
        self.assertTrue(argv_lines)
        for l in argv_lines:
            self.assertNotIn(TOKEN, l)
        self.assertIn('env-token:' + TOKEN, log)
        homes = [l[5:] for l in log.splitlines() if l.startswith('home:')]
        self.assertTrue(all(h != str(Path.home()) and not os.path.exists(h) for h in homes))

    def test_bws_failure_does_not_echo_its_stderr(self):
        r = self.run_cli('check', env={'FAKE_BWS_FAIL': '1'})
        self.assertEqual(r.returncode, 1)
        self.assertNotIn('boom', r.stdout + r.stderr)

    # --- refusals ---
    def test_short_secret_is_refused(self):
        self.set_secrets({'pin': json.dumps({'username': 'u', 'password': '1234'})})
        r = self.child('print(1)', 'P=pin')
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn('1234', r.stdout + r.stderr)

    def test_unknown_secret_and_field(self):
        self.assertNotEqual(self.child('pass', 'X=nope').returncode, 0)
        r = self.child('pass', 'X=gym.nofield')
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn(PASSWORD, r.stderr)

    def test_bad_json_error_does_not_echo_value(self):
        self.set_secrets({'raw': 'plainsecretvalue'})
        r = self.child('pass', 'X=raw.username')
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn('plainsecretvalue', r.stdout + r.stderr)
        self.assertEqual(self.child('print(1)', 'X=raw').returncode, 0)

    def test_usage_errors(self):
        for args in (['run'], ['run', '--env', 'X=gym'], ['run', '--env', 'bad', '--', 'true'], ['nope'], []):
            self.assertEqual(self.run_cli(*args).returncode, 2, args)

    def test_no_command_prints_a_secret(self):
        for args in (['list'], ['check']):
            r = self.run_cli(*args)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn(PASSWORD, r.stdout + r.stderr)
            self.assertNotIn(USER, r.stdout + r.stderr)
        self.assertIn('gym\thttps://gym.example', self.run_cli('list').stdout)

    def test_no_printing_get_command(self):
        self.assertNotIn('get', agent_cred.COMMANDS)

    # --- keyring states: never prompt, say why ---
    def test_locked_keyring_exits_3(self):
        self.locked.write_text('')
        r = self.run_cli('check')
        self.assertEqual(r.returncode, 3)
        self.assertIn('locked', r.stderr)

    def test_no_token_exits_4(self):
        self.token.unlink()
        self.assertEqual(self.run_cli('check').returncode, 4)

    def test_set_token_goes_through_stdin(self):
        with mock.patch.dict(os.environ, self.env), mock.patch.object(agent_cred, 'TEST', True):
            agent_cred.keyring_set(TOKEN)
        self.assertIn(TOKEN, self.stdin_log.read_text())
        self.assertNotIn(TOKEN, self.log.read_text())

    def test_set_token_rejects_unsafe_characters(self):
        with self.assertRaises(agent_cred.Fail):
            agent_cred.keyring_set('a b')
        with self.assertRaises(agent_cred.Fail):
            agent_cred.keyring_set('a"b')

    def test_setup_requires_a_terminal(self):
        self.assertEqual(self.run_cli('setup').returncode, 2)

    def test_credentials_cannot_be_created_through_argv(self):
        self.assertEqual(self.run_cli('add', 'x').stderr, self.run_cli().stderr)
        self.assertNotIn('"secret", "create"', SCRIPT.read_text())

    def test_source_has_no_token_in_argv_patterns(self):
        src = SCRIPT.read_text()
        self.assertNotIn('--access-token', src)
        self.assertNotIn('"-w", token', src)
        self.assertNotIn('osascript', src)
        self.assertNotIn('sfltool', src)

    # --- review fixes ---
    def test_short_non_password_field_is_refused(self):
        self.set_secrets({'pin': json.dumps({'username': 'u', 'password': 'longenough1', 'pin': '1234'})})
        r = self.child('print(1)', 'P=pin.pin')
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn('1234', r.stdout + r.stderr)

    def test_short_username_passes_through(self):
        self.set_secrets({'s': json.dumps({'username': 'bob', 'password': PASSWORD})})
        r = self.child('import os; print(os.environ["U"])', 'U=s.username')
        self.assertEqual(r.stdout.strip(), 'bob')

    def test_reader_closing_early_does_not_hang(self):
        code = 'import os\nfor _ in range(20000): print(os.environ["GYM_PASS"], "x" * 80)'
        e = dict(self.env)
        p = subprocess.Popen([sys.executable, '-I', str(SCRIPT), 'run', '--env', 'GYM_PASS=gym', '--',
                              sys.executable, '-c', code], env=e, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        p.stdout.read(10)
        p.stdout.close()
        self.assertIsNotNone(p.wait(timeout=30))

    def test_endless_child_stops_when_reader_leaves(self):
        p = subprocess.Popen([sys.executable, '-I', str(SCRIPT), 'run', '--env', 'GYM_PASS=gym', '--', 'yes'],
                             env=dict(self.env), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        p.stdout.read(10)
        p.stdout.close()
        self.assertNotEqual(p.wait(timeout=30), 0)

    def test_signal_exit_code(self):
        self.assertEqual(self.child('import os,signal; os.kill(os.getpid(), signal.SIGTERM)').returncode, 143)

    def test_missing_command_is_clean(self):
        r = self.run_cli('run', '--env', 'GYM_PASS=gym', '--', '/nonexistent/prog')
        self.assertEqual(r.returncode, 127)
        self.assertNotIn('Traceback', r.stderr)

    def test_unpadded_and_basic_auth_forms_are_redacted(self):
        import base64 as b
        forms = [b.b64encode(PASSWORD.encode()).decode().rstrip('='),
                 b.b64encode(('%s:%s' % (USER, PASSWORD)).encode()).decode(),
                 b.b64encode(('%s:%s' % (USER + 'zz', PASSWORD)).encode()).decode(),
                 b.b64encode(('%s:%s' % (USER + 'z', PASSWORD)).encode()).decode(),
                 urllib.parse.quote(PASSWORD, safe='').lower()]
        for f in forms:
            r = self.child('print(%r)' % f)
            self.assertNotIn(f, r.stdout, f)

    def test_non_string_value_is_not_a_crash(self):
        self.secrets.write_text(json.dumps([{'key': 'n', 'value': None}]))
        r = self.child('print(1)', 'X=n')
        self.assertNotIn('Traceback', r.stderr)
        self.assertNotEqual(r.returncode, 0)

    def test_list_strips_control_characters(self):
        self.set_secrets({'a\x1b[31mb': 'v'})
        self.assertNotIn('\x1b', self.run_cli('list').stdout)

    def test_linux_locked_keyring_exits_3(self):
        with mock.patch.object(agent_cred.sys, 'platform', 'linux'), mock.patch.dict(os.environ, self.env), \
                mock.patch.object(agent_cred, 'TEST', True):
            self.locked.write_text('')
            with self.assertRaises(agent_cred.Fail) as cm:
                agent_cred.keyring_get()
            self.assertEqual(cm.exception.code, 3)
            self.locked.unlink()
            self.assertEqual(agent_cred.keyring_get(), TOKEN)
            self.token.unlink()
            with self.assertRaises(agent_cred.Fail) as cm:
                agent_cred.keyring_get()
            self.assertEqual(cm.exception.code, 4)

    # --- redactor unit tests ---
    def test_redactor_holds_back_a_tail_and_flushes(self):
        red = agent_cred.Redactor({'k': 'abcdefghij'})
        out = red.feed(b'xxabcde') + red.feed(b'fghijyy') + red.finish()
        self.assertEqual(out, b'xx[REDACTED:k]yy')

    # --- deployment ---
    def test_script_is_executable_python_with_shebang(self):
        self.assertTrue(SCRIPT.read_text().startswith('#!/usr/bin/env python3'))

    def test_deploy_task_installs_it(self):
        text = DEPLOY.read_text()
        self.assertIn('agent-cred.py', text)
        self.assertIn('when: packages_install_binaries | bool\n  block:', text)
        self.assertLess(text.index('when: packages_install_binaries | bool'), text.index('Pick the bws release asset'))
        self.assertIn('.local/bin/agent-cred', text)
        self.assertIn('"0755"', text)


if __name__ == '__main__':
    unittest.main()
