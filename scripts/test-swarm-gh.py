#!/usr/bin/env python3
"""roles/claude/files/swarm-gh.py: the read-only gh wrapper, run against a fake gh and a throwaway HOME. Modes are set
explicitly, so no test depends on the umask."""
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / 'roles/claude/files/swarm-gh.py'
TOKEN = 'github_pat_EXAMPLE0123456789abcdefghij_KLMNOP'

FAKE_GH = f'''#!{sys.executable}
import json, os, sys
config = os.environ.get('GH_CONFIG_DIR', '')
record = {{
    'argv': sys.argv[1:],
    'env': {{k: v for k, v in os.environ.items() if k.startswith(('GH_', 'GITHUB_')) or k == 'DEBUG'}},
    'config_listing': sorted(os.listdir(config)) if os.path.isdir(config) else None,
    'config_mode': (os.stat(config).st_mode & 0o777) if os.path.isdir(config) else None,
    'stdin_is_tty': os.isatty(0),
}}
with open(os.environ['FAKE_GH_RECORD'], 'w') as handle:
    json.dump(record, handle)
mode = os.environ.get('FAKE_GH_MODE', '')
if mode == 'leak':
    print('token is ' + os.environ['GH_TOKEN'])
    print('err ' + os.environ['GH_TOKEN'], file=sys.stderr)
    sys.exit(0)
if mode == 'bad-credentials':
    print('HTTP 401: Bad credentials', file=sys.stderr)
    sys.exit(1)
if mode == 'offline':
    print('dial tcp: lookup api.github.com: no such host', file=sys.stderr)
    sys.exit(1)
if sys.argv[1:3] == ['api', 'rate_limit']:
    print('5000')
    sys.exit(0)
print('fake gh output')
sys.exit(int(os.environ.get('FAKE_GH_EXIT', '0')))
'''


class SwarmGh(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.home = self.dir / 'home'
        self.home.mkdir()
        self.fake = self.dir / 'fake-gh'
        self.fake.write_text(FAKE_GH)
        self.fake.chmod(0o755)
        self.record = self.dir / 'record.json'
        text = SOURCE.read_text()
        replaced, count = re.subn(r'^REAL_GH_CANDIDATES = .*$', f'REAL_GH_CANDIDATES = ({str(self.fake)!r},)', text, flags=re.M)
        self.assertEqual(count, 1)
        self.script = self.dir / 'swarm-gh'
        self.script.write_text(replaced)
        self.script.chmod(0o755)
        self.swarm = self.home / '.config/laptop-setup/swarm'
        self.token_file = self.swarm / 'gh-review-token'

    def put_token(self, token=TOKEN, file_mode=0o600, dir_mode=0o700, newline='\n'):
        self.swarm.mkdir(parents=True, exist_ok=True)
        self.token_file.write_text(token + newline)
        self.token_file.chmod(file_mode)
        for folder in (self.swarm, self.swarm.parent):
            folder.chmod(dir_mode)

    def run_wrapper(self, *args, **extra):
        env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(self.home), 'FAKE_GH_RECORD': str(self.record),
               'GH_TOKEN': 'github_pat_FROM_THE_CALLER_ENVIRONMENT_0123456789', 'GITHUB_TOKEN': 'caller-github-token',
               'GH_HOST': 'evil.example.com', 'GH_CONFIG_DIR': str(self.dir / 'callers-gh-config'), 'DEBUG': 'api'}
        env.update(extra)
        return subprocess.run([sys.executable, '-I', str(self.script), *args], env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=60)

    def recorded(self):
        return json.loads(self.record.read_text())

    # allowed forms

    def test_allowed_read_forms_pass_their_arguments_to_gh(self):
        self.put_token()
        forms = [
            ['pr', 'view', '123', '--repo', 'owner/repo'], ['pr', 'diff', '5', '-R', 'owner/repo'],
            ['pr', 'list', '--repo', 'owner/repo', '--state', 'open', '--json', 'number,title'],
            ['pr', 'checks', '5', '--repo', 'github.com/owner/repo'], ['pr', 'status'], ['issue', 'view', '9', '-R', 'o/r'],
            ['issue', 'list', '-R', 'o/r'], ['repo', 'view', 'o/r'], ['run', 'list', '-R', 'o/r'], ['run', 'view', '1', '-R', 'o/r'],
            ['release', 'list', '-R', 'o/r'], ['search', 'prs', 'is:open repo:o/r'], ['search', 'code', 'foo', '--repo', 'o/r'],
            ['pr', 'view', 'https://github.com/o/r/pull/3'],
            ['api', 'repos/o/r/pulls/3/comments'], ['api', '-X', 'GET', 'repos/o/r/pulls/3'],
            ['api', '--method=GET', '--jq', '.title', 'repos/o/r/pulls/3'], ['api', '-H', 'Accept: application/vnd.github+json', 'repos/o/r'],
            ['api', '--paginate', 'repos/o/r/pulls'], ['api', 'graphql', '-f', 'query={ viewer { login } }'],
        ]
        for form in forms:
            self.record.unlink(missing_ok=True)
            result = self.run_wrapper(*form)
            self.assertEqual(result.returncode, 0, (form, result.stderr))
            self.assertIn('fake gh output', result.stdout, form)
            self.assertEqual(self.recorded()['argv'], form)

    def test_gh_exit_status_and_output_pass_through(self):
        self.put_token()
        result = self.run_wrapper('pr', 'view', '1', '-R', 'o/r', FAKE_GH_EXIT='3')
        self.assertEqual(result.returncode, 3)
        self.assertIn('fake gh output', result.stdout)

    # refusals

    def test_other_commands_and_writes_are_refused_without_running_gh(self):
        self.put_token()
        refused = [
            [], ['--version'], ['auth', 'status'], ['auth', 'token'], ['config', 'set', 'x', 'y'], ['extension', 'install', 'x'],
            ['alias', 'set', 'a', 'b'], ['secret', 'list'], ['ssh-key', 'list'], ['gpg-key', 'list'], ['codespace', 'list'],
            ['pr', 'merge', '1'], ['pr', 'comment', '1', '-b', 'x'], ['pr', 'review', '1', '--approve'], ['pr', 'create'],
            ['pr', 'close', '1'], ['pr', 'edit', '1'], ['pr', 'checkout', '1'], ['issue', 'create'], ['issue', 'comment', '1'],
            ['repo', 'create', 'x'], ['repo', 'delete', 'x'], ['repo', 'fork', 'o/r'], ['repo', 'clone', 'o/r'],
            ['run', 'rerun', '1'], ['run', 'cancel', '1'], ['release', 'create', 'v1'], ['release', 'delete', 'v1'],
            ['workflow', 'run', 'x'], ['gist', 'create'], ['label', 'create', 'x'], ['browse'], ['pr'], ['pr', '-h'],
            ['-R', 'o/r', 'pr', 'view'], ['pr', 'view', '--verbose'], ['pr', 'view', '1', '--verbose=true'],
            ['pr', 'view', '1', '-R', 'ghe.example.com/o/r'], ['pr', 'view', '1', '--repo=ghe.example.com/o/r'],
            ['pr', 'view', '1', '--hostname', 'ghe.example.com'], ['pr', 'view', '1', '--hostname=ghe.example.com'],
            ['pr', 'view', 'https://ghe.example.com/o/r/pull/1'], ['api', 'repos/o/r', '--hostname', 'ghe.example.com'],
            ['api', '-X', 'POST', 'repos/o/r/issues'], ['api', '-X', 'DELETE', 'repos/o/r'], ['api', '--method', 'PATCH', 'repos/o/r'],
            ['api', '--method=put', 'repos/o/r'], ['api', '-XPOST', 'repos/o/r'], ['api', 'repos/o/r/issues', '-f', 'title=x'],
            ['api', 'repos/o/r/issues', '-F', 'title=x'], ['api', 'repos/o/r', '--input', 'body.json'],
            ['api', 'repos/o/r', '--input=-'], ['api', '-H', 'Authorization: token abc', 'repos/o/r'],
            ['api', '-H', 'X-HTTP-Method-Override: DELETE', 'repos/o/r'], ['api'], ['api', 'a', 'b'],
            ['api', 'graphql', '-f', 'query=mutation { addStar(input:{starrableId:"x"}) { clientMutationId } }'],
            ['api', 'graphql', '-f', 'query=@query.graphql'], ['api', 'graphql', '-F', 'query=@-'], ['api', 'graphql'],
            ['api', 'graphql', '-f', 'query={ viewer { login } }', '--input', 'x'], ['api', '--unknown', 'repos/o/r'],
            ['api', 'https://ghe.example.com/api/v3/repos/o/r'],
        ]
        for args in refused:
            self.record.unlink(missing_ok=True)
            result = self.run_wrapper(*args)
            self.assertEqual(result.returncode, 2, (args, result.stdout, result.stderr))
            self.assertFalse(self.record.exists(), f'gh ran for {args}')
            self.assertEqual(result.stdout, '', args)
            self.assertEqual(len(result.stderr.strip().splitlines()), 1, (args, result.stderr))
            self.assertIn('refused', result.stderr, args)

    # the token

    def test_the_token_reaches_only_the_childs_environment(self):
        self.put_token()
        result = self.run_wrapper('pr', 'view', '1', '-R', 'o/r')
        self.assertEqual(result.returncode, 0, result.stderr)
        record = self.recorded()
        self.assertEqual(record['env']['GH_TOKEN'], TOKEN)
        self.assertNotIn(TOKEN, ' '.join(record['argv']))
        self.assertNotIn(TOKEN, result.stdout + result.stderr)
        # nothing of the caller's gh state or identity survives
        self.assertEqual(record['env']['GH_HOST'], 'github.com')
        self.assertNotIn('GITHUB_TOKEN', record['env'])
        self.assertNotIn('DEBUG', record['env'])
        self.assertNotIn('callers-gh-config', record['env']['GH_CONFIG_DIR'])
        self.assertEqual(record['env']['GH_PROMPT_DISABLED'], '1')
        self.assertFalse(record['stdin_is_tty'])

    def test_gh_config_dir_is_an_empty_private_directory_that_is_removed(self):
        self.put_token()
        self.assertEqual(self.run_wrapper('pr', 'view', '1', '-R', 'o/r').returncode, 0)
        record = self.recorded()
        self.assertEqual(record['config_listing'], [])
        self.assertEqual(record['config_mode'], 0o700)
        self.assertFalse(os.path.exists(record['env']['GH_CONFIG_DIR']))
        self.assertFalse((self.home / '.config/gh').exists())

    def test_a_token_in_gh_output_is_masked(self):
        self.put_token()
        result = self.run_wrapper('pr', 'view', '1', '-R', 'o/r', FAKE_GH_MODE='leak')
        self.assertEqual(result.returncode, 0)
        self.assertNotIn(TOKEN, result.stdout + result.stderr)
        self.assertIn('token is ***', result.stdout)
        self.assertIn('err ***', result.stderr)

    def test_the_token_file_may_lack_the_trailing_newline_but_not_be_empty_or_malformed(self):
        self.put_token(newline='')
        self.assertEqual(self.run_wrapper('pr', 'status').returncode, 0)
        for bad in ['', 'ghp_' + 'a' * 36, 'github_pat_short', TOKEN + ' extra words', 'not a token']:
            self.record.unlink(missing_ok=True)
            self.put_token(bad)
            result = self.run_wrapper('pr', 'status')
            self.assertEqual(result.returncode, 2, bad)
            self.assertFalse(self.record.exists(), bad)
            self.assertIn('no usable token', result.stderr)
            self.assertNotIn(TOKEN, result.stderr)

    def test_fails_closed_without_a_private_regular_token_file(self):
        self.assertEqual(self.run_wrapper('pr', 'status').returncode, 2)  # no file at all
        self.assertIn('make gh-review-token', self.run_wrapper('pr', 'status').stderr)
        cases = {
            'file readable by the group': dict(file_mode=0o640),
            'file readable by everyone': dict(file_mode=0o644),
            'file writable by the group': dict(file_mode=0o620),
            'folder open to the group': dict(dir_mode=0o750),
            'folder open to others': dict(dir_mode=0o755),
        }
        for name, kwargs in cases.items():
            self.record.unlink(missing_ok=True)
            self.put_token(**kwargs)
            result = self.run_wrapper('pr', 'status')
            self.assertEqual(result.returncode, 2, name)
            self.assertFalse(self.record.exists(), name)
            self.assertNotIn(TOKEN, result.stdout + result.stderr, name)

    def test_symlinks_on_the_token_path_are_refused(self):
        self.put_token()
        real = self.dir / 'elsewhere-token'
        real.write_text(TOKEN + '\n')
        real.chmod(0o600)
        self.token_file.unlink()
        self.token_file.symlink_to(real)
        result = self.run_wrapper('pr', 'status')
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.record.exists())
        self.assertIn('symlink', result.stderr)
        self.token_file.unlink()
        self.token_file.write_text(TOKEN + '\n')
        self.token_file.chmod(0o600)
        moved = self.dir / 'moved-swarm'
        self.swarm.rename(moved)
        self.swarm.symlink_to(moved)
        self.assertEqual(self.run_wrapper('pr', 'status').returncode, 2)
        self.assertFalse(self.record.exists())

    # --check

    def test_check_reports_the_token_state_in_its_exit_status(self):
        self.assertEqual(self.run_wrapper('--check').returncode, 1)  # no token
        self.put_token()
        result = self.run_wrapper('--check')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((result.stdout, self.recorded()['argv'][:2]), ('', ['api', 'rate_limit']))  # prints nothing
        self.assertEqual(self.run_wrapper('--check', FAKE_GH_MODE='bad-credentials').returncode, 1)
        self.assertEqual(self.run_wrapper('--check', FAKE_GH_MODE='offline').returncode, 75)
        self.put_token(file_mode=0o644)
        self.assertEqual(self.run_wrapper('--check').returncode, 1)
        self.assertNotEqual(self.run_wrapper('--check', 'x').returncode, 0)  # --check takes no other arguments

    def test_a_missing_gh_is_a_clear_failure(self):
        self.put_token()
        self.fake.unlink()
        result = self.run_wrapper('pr', 'status')
        self.assertEqual(result.returncode, 2)
        self.assertIn('gh is not installed', result.stderr)
        self.assertEqual(self.run_wrapper('--check').returncode, 75)

    def test_the_real_gh_comes_from_fixed_paths_not_path_or_the_environment(self):
        text = SOURCE.read_text()
        self.assertRegex(text, r"(?m)^REAL_GH_CANDIDATES = \(")
        self.assertNotIn('shutil.which', text)
        self.assertNotRegex(text, r'os\.environ\.get\(.SWARM')  # no override of the binary by environment
        self.assertEqual(stat.S_IMODE(SOURCE.stat().st_mode) & 0o022, 0)


if __name__ == '__main__':
    unittest.main()
