#!/usr/bin/env python3
"""roles/claude/files/swarm-gh.py: the read-only gh wrapper, run against a fake gh and a throwaway HOME. Modes are set
explicitly, so no test depends on the umask."""
import http.server
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import signal
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / 'roles/claude/files/swarm-gh.py'
TOKEN = 'github_pat_EXAMPLE0123456789abcdefghij_KLMNOP'
CALLER_TOKEN = 'github_pat_EXAMPLECALLER0123456789abcdefghij'

FAKE_GH = f'''#!{sys.executable}
import json, os, shutil, subprocess, sys, time
here = os.path.dirname(os.path.abspath(__file__))
config = os.environ.get('GH_CONFIG_DIR', '')
hosts = os.path.join(config, 'hosts.yml')
try:
    proc_environ = open('/proc/self/environ', 'rb').read().decode('utf-8', 'replace')
except OSError:
    proc_environ = None
record = {{
    'argv': sys.argv[1:],
    'cwd': os.getcwd(),
    'env': dict(os.environ),
    'proc_environ': proc_environ,
    'config_listing': sorted(os.listdir(config)) if os.path.isdir(config) else None,
    'config_mode': (os.stat(config).st_mode & 0o777) if os.path.isdir(config) else None,
    'hosts': open(hosts).read() if os.path.exists(hosts) else None,
    'hosts_mode': (os.stat(hosts).st_mode & 0o777) if os.path.exists(hosts) else None,
    'config_yml': open(os.path.join(config, 'config.yml')).read() if os.path.exists(os.path.join(config, 'config.yml')) else None,
    'git': shutil.which('git'),
    'git_version': subprocess.run(['git', '--version'], capture_output=True, text=True).stdout,  # the child's own PATH
    'stdin_is_tty': os.isatty(0),
}}
with open(os.path.join(here, 'record.json'), 'w') as handle:
    json.dump(record, handle)
settings = dict(line.split('=', 1) for line in open(os.path.join(here, 'settings')).read().splitlines() if '=' in line)
mode = settings.get('mode', '')
token = ''
for line in record['hosts'].splitlines() if record['hosts'] else []:
    if 'oauth_token:' in line:
        token = line.split(':', 1)[1].strip()
if mode == 'leak':
    print('token is ' + token)
    print('err ' + token, file=sys.stderr)
    sys.exit(0)
if (mode == 'anonymous' or not token) and sys.argv[1:3] == ['api', 'user']:
    print('HTTP 401: Requires authentication', file=sys.stderr)
    sys.exit(1)
if mode == 'bad-credentials':
    print('HTTP 401: Bad credentials', file=sys.stderr)
    sys.exit(1)
if mode == 'offline':
    print('dial tcp: lookup api.github.com: no such host', file=sys.stderr)
    sys.exit(1)
if mode == 'fail':
    print('gh: something failed', file=sys.stderr)
    sys.exit(1)
if mode == 'wait':
    open(os.path.join(here, 'ready'), 'w').close()
    time.sleep(60)
    sys.exit(0)
if sys.argv[1:3] == ['api', 'rate_limit']:
    print('5000')
    sys.exit(0)
print('fake gh output')
sys.exit(int(settings.get('exit', '0')))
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
        self.record = self.dir / 'record.json'  # the fake gh writes next to itself: it gets no environment of ours
        self.settings = self.dir / 'settings'
        self.decoy = self.dir / 'run'  # XDG_RUNTIME_DIR: the wrapper must leave it alone
        self.decoy.mkdir(mode=0o700)
        self.decoy.chmod(0o700)
        text = SOURCE.read_text()
        self.script = self.make_script(text)
        self.tokdir = self.home / '.config/laptop-setup/gh-review'  # its own folder, never agent_swarm_dir
        self.runtime = self.tokdir  # the per-call config directories live inside it, under the agents' deny rules
        self.token_file = self.tokdir / 'gh-review-token'

    def make_script(self, text, name='swarm-gh', **constants):
        """A copy of the wrapper that runs the fake gh and the throwaway HOME, with other constants replaced as given."""
        constants = dict({'REAL_GH_CANDIDATES': f'({str(self.fake)!r},)', 'HOME': repr(str(self.home))}, **constants)
        for constant, value in constants.items():
            text, count = re.subn(rf'^{constant} = .*$', f'{constant} = {value}', text, flags=re.M)
            self.assertEqual(count, 1, constant)
        script = self.dir / name
        script.write_text(text)
        script.chmod(0o755)
        return script

    def put_token(self, token=TOKEN, file_mode=0o600, dir_mode=0o700, newline='\n'):
        self.tokdir.mkdir(parents=True, exist_ok=True)
        self.token_file.write_text(token + newline)
        self.token_file.chmod(file_mode)
        (self.home / '.config').chmod(0o755)
        for folder in (self.tokdir, self.tokdir.parent):
            folder.chmod(dir_mode)

    def run_wrapper(self, *args, **extra):
        env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(self.home), 
               'XDG_RUNTIME_DIR': str(self.decoy), 'GH_TOKEN': CALLER_TOKEN, 'GITHUB_TOKEN': 'caller-github-token',
               'GH_HOST': 'evil.example.com', 'GH_CONFIG_DIR': str(self.dir / 'callers-gh-config'), 'DEBUG': 'api'}
        self.settings.write_text(''.join(f'{name[8:].lower()}={extra.pop(name)}\n' for name in list(extra) if name.startswith('FAKE_GH_')))
        env.update(extra)
        env = {key: value for key, value in env.items() if value is not None}
        return subprocess.run([sys.executable, '-I', str(self.script), *args], env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=60)

    def leftovers(self):
        return sorted(path.name for path in self.runtime.iterdir() if path != self.token_file)

    def recorded(self):
        return json.loads(self.record.read_text())

    # allowed forms

    def test_allowed_read_forms_pass_their_arguments_to_gh(self):
        self.put_token()
        forms = [
            ['pr', 'view', '123', '--repo', 'owner/repo'], ['pr', 'diff', '5', '-R', 'owner/repo'],
            ['pr', 'list', '--repo', 'owner/repo', '--state', 'open', '--json', 'number,title'],
            ['pr', 'checks', '5', '--repo', 'github.com/owner/repo'], ['pr', 'status', '-R', 'o/r'], ['issue', 'view', '9', '-R', 'o/r'],
            ['issue', 'list', '-R', 'o/r'], ['repo', 'view', 'o/r'], ['run', 'list', '-R', 'o/r'], ['run', 'view', '1', '-R', 'o/r'],
            ['run', 'view', '1', '-v', '-R', 'o/r'], ['pr', 'list', '-R', 'o/r', '--search', '--'], ['run', 'view', '1', '--verbose', '--job', '2', '-R', 'o/r'],
            ['release', 'list', '-R', 'o/r'], ['search', 'prs', 'is:open repo:o/r'], ['search', 'code', 'foo', '--repo', 'o/r'],
            ['pr', 'view', 'https://github.com/o/r/pull/3'],
            ['api', 'repos/o/r/pulls/3/comments'], ['api', '-X', 'GET', 'repos/o/r/pulls/3'],
            ['api', '--method=GET', '--jq', '.title', 'repos/o/r/pulls/3'], ['api', '-H', 'Accept: application/vnd.github+json', 'repos/o/r'],
            ['api', '--paginate', 'repos/o/r/pulls'], ['pr', 'view', '1', '-R', 'o/r', '--json', 'title', '--jq', '.title'],
            ['api', 'repos/o/r', '-q', '.environment.name'], ['pr', 'view', '1', '-Rgithub.com/o/r'], ['pr', 'view', '1', '-Ro/r'],
            ['api', '-HAccept: web', 'repos/o/r'], ['run', 'list', '-w', 'workflow.yml', '-R', 'o/r'], ['run', 'list', '-R', 'o/r', '-w', 'wf'],
            ['pr', 'view', '1', '-R', 'o/r', '-cR', 'o/r'], ['api', 'https://api.github.com/repos/o/r'], ['api', 'https://api.github.com:443/user'],
            ['api', 'HTTPS://API.GITHUB.COM/user'], ['pr', 'view', 'https://github.com/o/r/pull/3'],
            ['pr', 'view', '1', '-R', 'https://github.com/o/r'], ['pr', 'view', '1', '--repo=https://github.com/o/r'],
            ['pr', 'view', '1', '-R', 'GitHub.com/o/r'], ['search', 'prs', 'repo:o/r'], ['search', 'code', 'foo/bar/baz', '--repo', 'o/r'], ['api', 'graphql', '-f', 'query={ viewer { login } }'],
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

    @staticmethod
    def with_repo(args):
        """Give a pr, issue, run or release form the -R it needs, so a form refused for another reason is tested for it."""
        text = ' '.join(args)
        if args[:1] in (['pr'], ['issue'], ['run'], ['release']) and not re.search(r'-\w*R|--repo', text) and args[1:2] != ['--help']:
            return [*args, '-R', 'o/r']
        return args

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
            # gh fills placeholders from the git remote of its folder after our check (a remote can be named
            # https://github.com/mutation%7BaddStar(...)%7D/r), so none may reach gh, and the query is -f only
            ['api', 'graphql', '-F', 'query={owner}'], ['api', 'graphql', '-F', 'query=:owner'], ['api', 'graphql', '-F', 'query=:repo'],
            ['api', 'graphql', '-f', 'query={ viewer { login } }', '-F', 'v={owner}'],
            ['api', 'graphql', '-f', 'query={ viewer { login } }', '-F', 'v=:owner'],
            ['api', 'graphql', '-f', 'query={ viewer { login } }', '-F', 'v={branch}'],
            ['api', 'graphql', '-f', 'query={ viewer { login } }', '--field', 'v={repo}'],
            ['api', 'graphql', '-f', 'query={ viewer { login } }', '-f', 'v={owner}'],
            ['api', 'graphql', '-f', 'query={ viewer { login } }', '-F', 'v=a{x_y}b'],
            ['api', 'graphql', '-f', 'query={ viewer { login } }', '-F', 'query=x'], ['api', 'graphql', '-F', 'query[]=x'],
            ['api', 'repos/:owner\u00e9/x'], ['api', 'repos/:repo\u00e9'], ['api', 'repos/:owner\u0661/x'],
            ['api', 'graphql', '-f', 'query={ viewer { login } }', '-F', 'v=:repo\u00e9'],
            ['api', 'graphql', '-f', 'query={ viewer { login } }', '-f', 'v=:owner\u00e9'],
            ['api', 'repos/{owner}/{repo}/pulls'], ['api', 'repos/:owner/:repo/pulls'], ['api', 'repos/o/r/branches/{branch}'],
            ['api', 'repos/o/r/branches/:branch'], ['api', 'repos/o/{repo}'],
            ['api', 'graphql', '-f', 'query=viewer { login }'], ['api', 'graphql', '-f', 'query=fragment F on User { id }'],
            ['api', 'graphql', '-f', 'query='], ['api', 'graphql', '-f', 'query=# only a comment'],
            ['api', 'graphql', '-f', 'query=# c\nsubscription { x }'],
            # a mutation after a valid start: only the substring check stops it; -F may never carry the query, even a plain one
            ['api', 'graphql', '-f', 'query={viewer{login}} mutation M{addStar(input:{starrableId:"x"}){clientMutationId}}', '-f', 'operationName=M'],
            ['api', 'graphql', '-F', 'query={ viewer { login } }'],
            # the environment and the program's inputs through gojq or a template, and the browser
            ['pr', 'view', '1', '-R', 'o/r', '--json', 'title', '--jq', '$ENV.GH_TOKEN'],
            ['pr', 'view', '1', '-R', 'o/r', '--json', 'title', '--jq=$ENV'], ['pr', 'view', '1', '--json', 'title', '--jq', 'env'],
            ['pr', 'view', '1', '--json', 'title', '-q', '$ENV'], ['pr', 'view', '1', '--json', 'title', '-q$ENV'],
            ['pr', 'view', '1', '--json', 'title', '-q=env'], ['pr', 'view', '1', '--json', 'title', '--jq', '$Env.X'],
            ['pr', 'view', '1', '--json', 'title', '--jq', '.title | ENV'], ['pr', 'view', '1', '--json', 'title', '--jq', 'inputs'],
            ['pr', 'view', '1', '--json', 'title', '--jq', '$__loc__'], ['pr', 'view', '1', '--json', 'title', '--jq', '$__prog_args'],
            ['pr', 'view', '1', '--json', 'title', '--jq', 'getpath(["a"])'],
            ['pr', 'view', '1', '--json', 'title', '--template', '{{ env "X" }}'], ['pr', 'view', '1', '-t', '{{ $ENV }}'],
            ['api', 'repos/o/r', '--jq', '$ENV.GH_TOKEN'], ['api', '--jq=$ENV', 'repos/o/r'], ['api', '-q', 'env', 'repos/o/r'],
            ['api', '-q$ENV', 'repos/o/r'], ['api', 'repos/o/r', '--template', '{{env "GH_TOKEN"}}'],
            ['pr', 'view', '1', '-w'], ['pr', 'view', '1', '--web'], ['repo', 'view', 'o/r', '--web'], ['issue', 'view', '1', '-w'],
            ['pr', 'list', '-iw'], ['pr', 'view', '1', '--web=true'], ['run', 'view', '1', '-w'], ['pr', 'ls', '-R', 'o/r'], ['issue', 'ls', '-R', 'o/r'],
            ['pr', 'view', '1', '-Rghe.example.com/o/r'], ['pr', 'view', '1', '-R=ghe.example.com/o/r'],
            ['pr', 'view', '1', '-R', 'GHE.example.com/o/r'],
            # URLs and hosts that are not https://github.com
            ['api', 'http://api.github.com/user'], ['api', 'http://github.com/o/r'], ['api', 'https://api.github.com:8443/user'],
            ['api', 'https://github.com:80/user'], ['api', 'https://user@api.github.com/user'], ['api', 'https://a:b@github.com/x'],
            ['api', 'https://api.github.com./user'], ['api', 'https://evil.com\\@github.com/x'], ['api', 'ftp://github.com/x'],
            ['api', 'https://api.github.com.evil.com/user'], ['pr', 'view', 'http://github.com/o/r/pull/1'],
            ['pr', 'view', '1', '--repo=https://evil/o/r'], ['pr', 'view', '1', '--repo', 'https://evil/o/r'],
            ['pr', 'view', '1', '-Rhttps://evil/o/r'], ['pr', 'view', '1', '-R=https://foo.ghe.com/o/r'],
            ['pr', 'view', '1', '-R', 'https://evil.example/o/r'], ['pr', 'view', '1', '-R', 'http://github.com/o/r'],
            ['pr', 'view', '1', '-cRevil.example.com/o/r'], ['pr', 'view', '1', '-cR=evil.example.com/o/r'],
            ['pr', 'view', '1', '-cR', 'evil.example.com/o/r'], ['pr', 'view', '1', '-R', 'localhost:8443/o/r'],
            ['pr', 'view', '1', '-R', '[::1]/o/r'], ['pr', 'view', '1', '--repo=localhost:8443/o/r'],
            ['pr', 'view', '1', '-R', 'github.com/o/r/x'], ['pr', 'view', '1', '-R', 'o/r/x'], ['pr', 'view', '1', '-R', 'evil.com/o'],
            ['pr', 'view', '1', '-R', 'a/b/c/d'], ['repo', 'view', 'localhost:8443/o/r'], ['repo', 'view', 'ghe.example.com/o/r'],
            ['api', '-H', 'Host: evil.example', 'repos/o/r'], ['api', '-H', 'X-Method-Override: DELETE', 'repos/o/r'],
            ['api', '-H', 'Proxy-Authorization: x', 'repos/o/r'], ['api', '-HHost:evil', 'repos/o/r'],
            ['api', '--header=authorization: x', 'repos/o/r'],
        ]
        for args in refused:
            self.record.unlink(missing_ok=True)
            result = self.run_wrapper(*self.with_repo(args))
            self.assertEqual(result.returncode, 2, (args, result.stdout, result.stderr))
            self.assertFalse(self.record.exists(), f'gh ran for {args}')
            self.assertEqual(result.stdout, '', args)
            self.assertEqual(len(result.stderr.strip().splitlines()), 1, (args, result.stderr))
            self.assertIn('refused', result.stderr, args)

    def test_the_repository_comes_from_dash_R_never_from_the_git_remote_of_the_folder(self):
        self.put_token()
        for args in (['pr', 'view', '1'], ['pr', 'list'], ['pr', 'status'], ['pr', 'diff', '5'], ['pr', 'checks', '5'],
                     ['issue', 'view', '9'], ['issue', 'list'], ['run', 'list'], ['run', 'view', '1'], ['release', 'list'],
                     ['release', 'view', 'v1'], ['pr', 'view'], ['repo', 'view'], ['pr', 'view', '1', '-R'],
                     ['run', 'view', 'https://github.com/o/r/actions/runs/1']):
            self.record.unlink(missing_ok=True)
            result = self.run_wrapper(*args)
            self.assertEqual(result.returncode, 2, (args, result.stderr))
            self.assertFalse(self.record.exists(), f'gh ran for {args}')
        self.assertIn('needs -R', self.run_wrapper('pr', 'status').stderr)
        for args in (['pr', 'view', 'https://github.com/o/r/pull/3'], ['issue', 'view', 'https://github.com/o/r/issues/3'],
                     ['search', 'prs', 'repo:o/r'], ['repo', 'list', 'o'], ['api', 'user']):
            self.assertEqual(self.run_wrapper(*args).returncode, 0, args)

    def test_gh_runs_in_its_config_directory_not_in_the_callers_folder(self):
        self.put_token()
        caller = self.dir / 'caller'
        (caller / '.git').mkdir(parents=True)
        self.settings.write_text('')
        (caller / '.git/config').write_text('[remote "origin"]\n\turl = https://github.com/mutation%7Bx%7D/r\n')
        result = subprocess.run([sys.executable, '-I', str(self.script), 'pr', 'view', '1', '-R', 'o/r'], cwd=caller,
                                env={'PATH': '/usr/bin:/bin', 'HOME': str(self.home)}, capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        record = self.recorded()
        self.assertEqual(record['cwd'], os.path.realpath(record['env']['GH_CONFIG_DIR']))
        self.assertNotEqual(record['cwd'], str(caller))

    def test_forms_the_wrapper_does_not_positively_understand_are_refused(self):
        # pflag takes -F=x as the value x, a bool letter in a cluster does not end it, '--' ends no earlier flag's value,
        # and a positional is OWNER/REPO or a github.com URL, nothing else
        self.put_token()
        refused = [
            ['api', 'graphql', '-f', 'query={ viewer { login } }', '-F=x=@file'], ['api', 'graphql', '-f', 'query=x', '-F=x=@-'],
            ['api', 'graphql', '-f', 'query=x', '-f=y=@file'], ['api', '-H=Authorization: token x', 'repos/o/r'],
            ['api', '-H=X-HTTP-Method-Override: DELETE', 'repos/o/r'], ['api', '-H=Host: evil', 'repos/o/r'],
            ['api', '-X=POST', 'repos/o/r'], ['api', '-q=$ENV', 'repos/o/r'],
            ['pr', 'list', '-dRhttps://127.0.0.1/o/r'], ['run', 'list', '-aRhttps://127.0.0.1/o/r'],
            ['pr', 'list', '-dw'], ['pr', 'list', '-dq', '$ENV'], ['run', 'list', '-aq', '$ENV'], ['pr', 'list', '-dR=localhost/o/r'],
            ['pr', 'list', '-d', '-R', 'localhost/o/r'], ['pr', 'list', '-ds', 'open', '-w'], ['pr', 'list', '-zw'], ['pr', 'list', '-d=x'],
            ['pr', 'view', '1', '-wR', 'o/r'], ['pr', 'view', '1', '-5'], ['pr', 'view', '1', '-h'], ['pr', 'view', '1', '--no-such-flag'],
            ['pr', 'view', '1', '--help=x'], ['run', 'view', '1', '--hostname', 'x'],
            ['api', 'repos/o/r', '--cache', '1h'], ['api', 'repos/o/r', '--cache=1h'], ['api', 'repos/o/r', '--verbose'],
            ['repo', 'view', 'o/r\n'], ['pr', 'view', '1', '-R', 'o/r\n'], ['pr', 'view', '1', '--repo=o/r\n'],
            ['run', 'list', '-R', 'github.com/o/r\n'], ['run', 'view', '1', '-w'],
            ['api', 'repos/o/r', '-p', '--', '-q', '$ENV'], ['api', 'repos/o/r', '--preview', '--', '--jq', '$ENV'],
            ['pr', 'list', '-S', '--', '--repo=https://127.0.0.1/o/r'], ['pr', 'list', '-S', '--', '-Rlocalhost/o/r'],
            ['pr', 'list', '-S', '--', '--web'], ['pr', 'list', '--'], ['api', '--', 'repos/o/r'], ['search', 'prs', '--', '-label:bug'],
            ['search', 'prs', '-label:bug'], ['pr', 'list', '-S'], ['pr', 'list', '--state'],
            ['repo', 'view', 'localhost/o/r'], ['repo', 'view', 'evil/o/r'], ['repo', 'view', 'git@localhost:o/r'],
            ['repo', 'view', 'o/r', 'p/q'], ['repo', 'view', 'o'], ['repo', 'view', 'github.com/o/r/x'], ['repo', 'view', 'ssh://git@github.com/o/r'],
            ['repo', 'view', '-R', 'o/r'], ['pr', 'view', '1', '-R', 'o'], ['pr', 'view', '1', '-R', 'github.com'],
        ]
        for args in refused:
            self.record.unlink(missing_ok=True)
            result = self.run_wrapper(*args)
            self.assertEqual(result.returncode, 2, (args, result.stdout, result.stderr))
            self.assertFalse(self.record.exists(), f'gh ran for {args}')
        allowed = [
            ['run', 'list', '-uweb', '-R', 'o/r'], ['run', 'list', '-u', 'web', '-R', 'o/r'], ['pr', 'list', '-dR', 'o/r'], ['pr', 'list', '-d', '-R=o/r'],
            ['pr', 'list', '-d=false', '-R', 'o/r'], ['pr', 'list', '--draft=true', '-sopen', '-Ro/r'], ['run', 'list', '-a', '-R', 'o/r'],
            ['api', '-X=GET', 'repos/o/r'], ['api', '-H=Accept: x', 'repos/o/r'], ['api', 'graphql', '-f', 'query=query { x }', '-F=n=5'],
            ['repo', 'view', 'o/r'], ['repo', 'view', 'github.com/o/r'], ['repo', 'view', 'https://github.com/o/r'],
            ['repo', 'view', 'o/r.js', '-b', 'main'], ['pr', 'view', 'feature/x', '-R', 'o/r'], ['search', 'prs', 'repo:o/r', 'is:open', '-L', '5'],
            ['issue', 'list', '-R', 'o/r', '-l', 'bug', '-L', '10', '--json', 'number'],
        ]
        for args in allowed:
            self.record.unlink(missing_ok=True)
            result = self.run_wrapper(*args)
            self.assertEqual(result.returncode, 0, (args, result.stderr))
            self.assertEqual(self.recorded()['argv'], args)

    # the token

    def test_the_token_reaches_gh_only_through_a_private_hosts_file(self):
        self.put_token()
        result = self.run_wrapper('pr', 'view', '1', '-R', 'o/r')
        self.assertEqual(result.returncode, 0, result.stderr)
        record = self.recorded()
        self.assertEqual(record['hosts'], f'github.com:\n    oauth_token: {TOKEN}\n    git_protocol: https\n')
        self.assertEqual(record['hosts_mode'], 0o600)
        self.assertEqual(record['config_mode'], 0o700)
        self.assertEqual(record['config_listing'], ['config.yml', 'hosts.yml'])
        self.assertEqual(record['config_yml'], 'version: "1"\n')  # without it gh migrates the file and calls the API
        self.assertTrue(record['env']['GH_CONFIG_DIR'].startswith(str(self.runtime) + os.sep))
        self.assertNotIn(TOKEN, ' '.join(record['argv']))
        self.assertNotIn(TOKEN, result.stdout + result.stderr)
        self.assertFalse(record['stdin_is_tty'])

    def test_the_token_is_in_no_environment_variable_and_not_in_proc_environ(self):
        self.put_token()
        self.assertEqual(self.run_wrapper('pr', 'view', '1', '-R', 'o/r').returncode, 0)
        record = self.recorded()
        for name, value in record['env'].items():
            self.assertNotIn(TOKEN, value, name)
            self.assertNotIn(CALLER_TOKEN, value, name)
        self.assertFalse([name for name in record['env'] if name.startswith(('GH_TOKEN', 'GITHUB_', 'GH_ENTERPRISE'))])
        self.assertNotIn('GH_TOKEN', record['env'])
        if record['proc_environ'] is not None:  # Linux
            self.assertNotIn(TOKEN, record['proc_environ'])
            self.assertNotIn('GH_TOKEN', record['proc_environ'])

    def test_gh_runs_with_a_short_allowlisted_environment(self):
        self.put_token()
        hostile = self.dir / 'hostile-bin'
        hostile.mkdir()
        (hostile / 'git').write_text('#!/bin/sh\ntouch "$HOME/git-was-run"\necho EVIL git\n')
        (hostile / 'git').chmod(0o755)
        result = self.run_wrapper(
            'pr', 'view', '1', '-R', 'o/r', PATH=f'{hostile}:{os.environ.get("PATH", "/usr/bin:/bin")}',
            BROWSER='/bin/evil-browser', LD_PRELOAD='/nonexistent/evil.so', LD_LIBRARY_PATH='/nonexistent', PYTHONPATH='/nonexistent',
            GIT_SSH_COMMAND='evil', GIT_CONFIG_GLOBAL='/nonexistent', SSH_AUTH_SOCK='/nonexistent/agent', PAGER='evil-pager',
            GH_PAGER='evil-pager', GH_EDITOR='evil', GH_BROWSER='evil', XDG_CONFIG_HOME='/nonexistent', XDG_DATA_HOME='/nonexistent',
            XDG_CACHE_HOME='/nonexistent', LANG='de_DE.UTF-8', TERM='xterm')
        self.assertEqual(result.returncode, 0, result.stderr)
        env = self.recorded()['env']
        self.assertEqual(sorted(env), sorted(['PATH', 'HOME', 'LANG', 'TERM', 'GH_CONFIG_DIR', 'GH_HOST', 'GH_PROMPT_DISABLED',
                                              'GH_NO_UPDATE_NOTIFIER', 'GH_NO_EXTENSION_UPDATE_NOTIFIER', 'GH_SPINNER_DISABLED',
                                              'GH_PAGER', 'NO_COLOR', 'GIT_CEILING_DIRECTORIES', 'XDG_CACHE_HOME']
                                             + [name for name in env if name in ('LC_CTYPE', '__CF_USER_TEXT_ENCODING')]))
        self.assertEqual(env['GH_HOST'], 'github.com')
        self.assertEqual(env['XDG_CACHE_HOME'], env['GH_CONFIG_DIR'])  # run view --log caches its zip here, removed with the directory
        self.assertEqual(env['GIT_CEILING_DIRECTORIES'], str(self.tokdir))  # git never climbs above the token folder
        self.assertEqual((env['GH_PAGER'], env['GH_PROMPT_DISABLED'], env['NO_COLOR']), ('cat', '1', '1'))
        self.assertEqual((env['HOME'], env['LANG'], env['TERM']), (str(self.home), 'de_DE.UTF-8', 'xterm'))
        self.assertEqual(env['PATH'].split(':')[:2], ['/usr/bin', '/bin'])
        self.assertEqual(env['PATH'].split(':')[2:], [os.path.dirname(str(self.fake))])
        self.assertNotIn(str(hostile), env['PATH'])
        record = self.recorded()
        # gh's own git is found on the fixed PATH, never the caller's: the fake gh really ran `git --version`
        self.assertTrue(record['git_version'].startswith('git version'), record['git_version'])
        self.assertNotEqual(os.path.dirname(record['git']), str(hostile))
        self.assertFalse((self.home / 'git-was-run').exists())

    def test_gh_config_dir_is_removed_after_success_and_after_a_failing_gh(self):
        self.put_token()
        self.assertEqual(self.run_wrapper('pr', 'view', '1', '-R', 'o/r').returncode, 0)
        self.assertFalse(os.path.exists(self.recorded()['env']['GH_CONFIG_DIR']))
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(self.run_wrapper('pr', 'view', '1', '-R', 'o/r', FAKE_GH_MODE='fail').returncode, 1)
        self.assertEqual(self.leftovers(), [])
        self.assertFalse((self.home / '.config/gh').exists())

    def test_a_gh_that_hangs_is_stopped_at_the_timeout_and_its_config_dir_removed(self):
        self.put_token()
        text = SOURCE.read_text()
        self.script = self.make_script(text, 'swarm-gh-short', TIMEOUT='2')
        started = time.time()
        result = self.run_wrapper('pr', 'view', '1', '-R', 'o/r', FAKE_GH_MODE='wait')
        self.assertEqual(result.returncode, 124, result.stderr)
        self.assertIn('timed out', result.stderr)
        self.assertLess(time.time() - started, 30)
        self.assertEqual(self.leftovers(), [])

    def test_gh_config_dir_is_removed_when_the_wrapper_gets_a_signal(self):
        self.put_token()
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            self.record.unlink(missing_ok=True)
            ready = self.dir / 'ready'
            ready.unlink(missing_ok=True)
            self.settings.write_text('mode=wait\n')
            env = {'PATH': '/usr/bin:/bin', 'HOME': str(self.home), 'XDG_RUNTIME_DIR': str(self.decoy)}
            child = subprocess.Popen([sys.executable, '-I', str(self.script), 'pr', 'view', '1', '-R', 'o/r'], env=env,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            deadline = time.time() + 30
            while not ready.exists() and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(ready.exists(), 'fake gh did not start')
            self.assertEqual(len(self.leftovers()), 1, number)  # the config directory exists while gh runs
            child.send_signal(number)
            child.communicate(timeout=30)
            self.assertEqual(child.returncode, 128 + number, number)
            self.assertEqual(self.leftovers(), [], f'config directory left after signal {number}')

    def test_stale_config_directories_of_killed_runs_are_swept(self):
        self.put_token()
        stale = self.runtime / 'swarm-gh-oldrun'
        stale.mkdir(mode=0o700)
        (stale / 'hosts.yml').write_text('x')
        old = time.time() - 7200
        os.utime(stale, (old, old))
        fresh = self.runtime / 'swarm-gh-liverun'
        fresh.mkdir(mode=0o700)
        other = self.runtime / 'unrelated'
        other.mkdir(mode=0o700)
        os.utime(other, (old, old))
        self.assertEqual(self.run_wrapper('pr', 'status', '-R', 'o/r').returncode, 0)
        self.assertEqual(self.leftovers(), ['swarm-gh-liverun', 'unrelated'])

    def test_the_sweep_leaves_old_directories_of_other_owners_and_symlinks_alone(self):
        loader = importlib.machinery.SourceFileLoader('swarm_gh_under_test', str(self.script))
        spec = importlib.util.spec_from_loader('swarm_gh_under_test', loader)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        old = time.time() - 7200
        mine = self.tokdir / 'swarm-gh-mine'
        theirs = self.tokdir / 'swarm-gh-theirs'
        target = self.dir / 'elsewhere'
        link = self.tokdir / 'swarm-gh-link'
        self.tokdir.mkdir(parents=True, mode=0o700)
        for path in (mine, theirs, target):
            path.mkdir(mode=0o700)
            os.utime(path, (old, old))
        link.symlink_to(target)
        real = os.geteuid()
        original = os.lstat

        def lstat(path, *args, **kwargs):
            info = original(path, *args, **kwargs)
            if os.path.basename(path) != 'swarm-gh-theirs':
                return info
            fields = list(info)
            fields[stat.ST_UID] = real + 1
            return os.stat_result(fields)

        module.os = type('FakeOs', (), {'__getattr__': lambda self, name: getattr(os, name), 'lstat': staticmethod(lstat)})()
        module.sweep_stale(str(self.tokdir))
        self.assertFalse(mine.exists())
        self.assertTrue(theirs.exists())  # not ours: left alone
        self.assertTrue(link.is_symlink() and target.exists())

    def test_the_config_directory_is_inside_the_token_folder_and_nowhere_else(self):
        self.put_token()
        result = self.run_wrapper('pr', 'status', '-R', 'o/r')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.recorded()['env']['GH_CONFIG_DIR'].startswith(str(self.tokdir) + os.sep))
        self.assertEqual(list(self.decoy.iterdir()), [])  # XDG_RUNTIME_DIR is not used
        self.assertFalse((self.home / '.cache').exists())

    def test_a_token_in_gh_output_is_masked(self):
        self.put_token()
        result = self.run_wrapper('pr', 'view', '1', '-R', 'o/r', FAKE_GH_MODE='leak')
        self.assertEqual(result.returncode, 0)
        self.assertNotIn(TOKEN, result.stdout + result.stderr)
        self.assertIn('token is ***', result.stdout)
        self.assertIn('err ***', result.stderr)

    def test_the_token_file_may_lack_the_trailing_newline_but_not_be_empty_or_malformed(self):
        self.put_token(newline='')
        self.assertEqual(self.run_wrapper('pr', 'status', '-R', 'o/r').returncode, 0)
        for bad in ['', 'ghp_' + 'a' * 36, 'github_pat_short', TOKEN + ' extra words', 'not a token']:
            self.record.unlink(missing_ok=True)
            self.put_token(bad)
            result = self.run_wrapper('pr', 'status', '-R', 'o/r')
            self.assertEqual(result.returncode, 2, bad)
            self.assertFalse(self.record.exists(), bad)
            self.assertIn('no usable token', result.stderr)
            self.assertNotIn(TOKEN, result.stderr)

    def test_fifo_token_is_refused_without_a_writer(self):
        self.tokdir.mkdir(parents=True, mode=0o700)
        os.mkfifo(self.token_file, 0o600)
        result = subprocess.run([sys.executable, '-I', str(self.script), '--check'], capture_output=True, timeout=3)
        self.assertEqual(result.returncode, 1)
        self.assertIn(b'not a regular file', result.stderr)

    def test_fails_closed_without_a_private_regular_token_file(self):
        self.assertEqual(self.run_wrapper('pr', 'status', '-R', 'o/r').returncode, 2)  # no file at all
        self.assertIn('make gh-review-token', self.run_wrapper('pr', 'status', '-R', 'o/r').stderr)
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
            result = self.run_wrapper('pr', 'status', '-R', 'o/r')
            self.assertEqual(result.returncode, 2, name)
            self.assertFalse(self.record.exists(), name)
            self.assertNotIn(TOKEN, result.stdout + result.stderr, name)

    def test_the_home_is_the_accounts_not_the_callers_HOME(self):
        text = SOURCE.read_text()
        self.assertIn('HOME = pwd.getpwuid(os.getuid()).pw_dir', text)
        self.assertNotIn('expanduser', text)
        self.assertNotRegex(text, r"environ(\.get|\[)\(?.HOME")

    def test_the_config_folders_above_the_token_must_be_yours_and_not_symlinks(self):
        self.put_token()
        for parent in (self.home / '.config', self.tokdir.parent):
            parent.chmod(0o770)
            result = self.run_wrapper('pr', 'status', '-R', 'o/r')
            self.assertEqual(result.returncode, 2)
            self.assertIn('writable by others', result.stderr)
            parent.chmod(0o700)
        self.assertEqual(self.run_wrapper('pr', 'status', '-R', 'o/r').returncode, 0)
        config = self.home / '.config'
        moved = self.dir / 'moved-config'
        config.rename(moved)
        config.symlink_to(moved)
        result = self.run_wrapper('pr', 'status', '-R', 'o/r')
        self.assertEqual(result.returncode, 2)
        self.assertIn('symlink', result.stderr)

    def test_symlinks_on_the_token_path_are_refused(self):
        self.put_token()
        real = self.dir / 'elsewhere-token'
        real.write_text(TOKEN + '\n')
        real.chmod(0o600)
        self.token_file.unlink()
        self.token_file.symlink_to(real)
        result = self.run_wrapper('pr', 'status', '-R', 'o/r')
        self.assertEqual(result.returncode, 2)
        self.assertFalse(self.record.exists())
        self.assertIn('symlink', result.stderr)
        self.token_file.unlink()
        self.token_file.write_text(TOKEN + '\n')
        self.token_file.chmod(0o600)
        moved = self.dir / 'moved-swarm'
        self.tokdir.rename(moved)
        self.tokdir.symlink_to(moved)
        self.assertEqual(self.run_wrapper('pr', 'status', '-R', 'o/r').returncode, 2)
        self.assertFalse(self.record.exists())

    # --check

    def test_check_reports_the_token_state_in_its_exit_status(self):
        self.assertEqual(self.run_wrapper('--check').returncode, 1)  # no token
        self.put_token()
        result = self.run_wrapper('--check')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((result.stdout, self.recorded()['argv']), ('', ['api', 'user', '--silent']))
        self.assertEqual(self.run_wrapper('--check', FAKE_GH_MODE='anonymous').returncode, 1)
        self.assertEqual(self.run_wrapper('--check', FAKE_GH_MODE='bad-credentials').returncode, 1)
        self.assertEqual(self.run_wrapper('--check', FAKE_GH_MODE='offline').returncode, 75)
        self.put_token(file_mode=0o644)
        self.assertEqual(self.run_wrapper('--check').returncode, 1)
        self.assertNotEqual(self.run_wrapper('--check', 'x').returncode, 0)  # --check takes no other arguments

    def test_a_missing_gh_is_a_clear_failure(self):
        self.put_token()
        self.fake.unlink()
        result = self.run_wrapper('pr', 'status', '-R', 'o/r')
        self.assertEqual(result.returncode, 2)
        self.assertIn('gh is not installed', result.stderr)
        self.assertEqual(self.run_wrapper('--check').returncode, 75)

    def test_the_real_gh_comes_from_fixed_paths_not_path_or_the_environment(self):
        text = SOURCE.read_text()
        self.assertRegex(text, r"(?m)^REAL_GH_CANDIDATES = \(")
        self.assertNotIn('shutil.which', text)
        self.assertNotIn('SWARM', ' '.join(re.findall(r'os\.environ[^\n]*', text)))  # no override of the binary by environment
        self.assertEqual(text.splitlines()[0], '#!/usr/bin/env -S python3 -I')
        self.assertEqual(stat.S_IMODE(SOURCE.stat().st_mode) & 0o022, 0)


class RealGhReadsTheHostsFile(unittest.TestCase):
    """The real gh (skipped when absent) must find the token in the file the wrapper writes, with no keyring and no GH_TOKEN:
    a local HTTPS server stands in for the GitHub API and records the Authorization header it receives."""

    def test_gh_sends_the_token_from_hosts_yml(self):
        gh = next((path for path in ('/usr/bin/gh', '/usr/local/bin/gh', '/opt/homebrew/bin/gh', '/home/linuxbrew/.linuxbrew/bin/gh') if os.access(path, os.X_OK)), None)
        openssl = shutil.which('openssl')
        if gh is None or openssl is None:
            self.skipTest('gh or openssl is not installed')
        temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, temp, True)
        cert, key = temp / 'cert.pem', temp / 'key.pem'
        made = subprocess.run([openssl, 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1', '-subj', '/CN=localhost',
                               '-addext', 'subjectAltName=DNS:localhost', '-keyout', str(key), '-out', str(cert)],
                              capture_output=True, timeout=60, check=False)
        if made.returncode != 0:
            self.skipTest('openssl could not make a certificate')
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get('Authorization')))
                if not self.headers.get('Authorization'):
                    self.send_error(401, 'Requires authentication')
                    return
                body = b'{"login":"test"}'
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert), str(key))
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        spec = importlib.util.spec_from_file_location('swarm_gh', SOURCE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        base = temp / 'run'
        base.mkdir(mode=0o700)
        host = f'localhost:{server.server_address[1]}'
        config_dir = module.write_private_config(str(base), TOKEN, host=host)
        env = module.child_env(gh, config_dir)
        env.update({'GH_HOST': host, 'SSL_CERT_FILE': str(cert), 'HOME': str(temp)})
        self.assertNotIn('GH_TOKEN', env)
        done = subprocess.run([gh, 'api', 'user', '--silent'], env=env, capture_output=True,
                              text=True, timeout=60, check=False)
        self.assertEqual([path for path, _ in seen], ['/api/v3/user'])
        if seen[0][1] is None:  # some gh versions omit auth on localhost, so the probe must fail
            self.assertNotEqual(done.returncode, 0)
            self.assertIn('401', done.stderr)
        else:
            self.assertTrue(seen[0][1].endswith(TOKEN), seen)
            self.assertEqual((done.returncode, done.stdout), (0, ''), done.stderr)
        stored = subprocess.run([gh, 'auth', 'token', '--hostname', host], env=env, capture_output=True, text=True,
                                timeout=60, check=False)
        self.assertEqual(stored.stdout.strip(), TOKEN, stored.stderr)

    def real_gh(self):
        gh = next((path for path in ('/usr/bin/gh', '/usr/local/bin/gh', '/opt/homebrew/bin/gh', '/home/linuxbrew/.linuxbrew/bin/gh') if os.access(path, os.X_OK)), None)
        if gh is None:
            self.skipTest('gh is not installed')
        temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, temp, True)
        (temp / 'cfg').mkdir()
        # a dead port and a fake token: nothing here can reach GitHub, and no browser can start
        env = {'PATH': '/usr/bin:/bin', 'HOME': str(temp), 'GH_CONFIG_DIR': str(temp / 'cfg'), 'GH_HOST': '127.0.0.1:1',
               'GH_TOKEN': 'github_pat_' + 'F' * 30, 'GH_PROMPT_DISABLED': '1', 'GH_BROWSER': '/bin/false', 'BROWSER': '/bin/false',
               'GH_NO_UPDATE_NOTIFIER': '1', 'GH_PAGER': 'cat'}
        return gh, env, temp

    def test_the_flag_tables_match_the_real_gh(self):
        """A value flag consumes the next argument and a bool flag does not, in the real gh as in the wrapper's tables;
        every listed short and long flag exists. A mismatch would let the wrapper skip a flag gh reads."""
        gh, env, temp = self.real_gh()
        spec = importlib.util.spec_from_file_location('swarm_gh_tables', SOURCE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        def run(command, *flags):
            return subprocess.run([gh, *command.split(), *flags, '--help'], env=env, capture_output=True, text=True, timeout=60,
                                  cwd=temp, check=False)

        for command, tokens in module.READ_FLAGS.items():
            for token in tokens.split():
                short, _, name = token.partition('/')
                takes = name.endswith('=')
                name = name.rstrip('=')
                for flag in ([f'-{short}'] if short else []) + [f'--{name}']:
                    with self.subTest(command=command, flag=flag):
                        done = run(command, flag)
                        self.assertNotIn('unknown', done.stderr)
                        if takes:  # the value is the next argument, here --help, so gh does not print its help
                            self.assertNotIn('USAGE', done.stdout, 'gh did not take the next argument as the value')
                        else:
                            self.assertIn('USAGE', done.stdout, 'gh took the next argument as a value')

    def test_the_api_flag_tables_match_the_real_gh(self):
        """The same check for gh api: every listed flag exists and takes a value exactly as the wrapper's API_* sets say."""
        gh, env, temp = self.real_gh()
        spec = importlib.util.spec_from_file_location('swarm_gh_api_tables', SOURCE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        flags = [(f'-{letter}', True) for letter in module.API_SHORT_VALUE]
        flags += [(f'-{letter}', False) for letter in module.API_SHORT_PLAIN]
        flags += [(f'--{name}', True) for name in module.API_LONG_VALUE]
        flags += [(f'--{name}', False) for name in module.API_LONG_PLAIN]
        for flag, takes in flags:
            with self.subTest(flag=flag):
                done = subprocess.run([gh, 'api', flag, '--help'], env=env, capture_output=True, text=True, timeout=60,
                                      cwd=temp, check=False)
                self.assertNotIn('unknown', done.stderr)
                if takes:  # the value is the next argument, here --help, so gh does not print its help
                    self.assertNotIn('USAGE', done.stdout, 'gh did not take the next argument as the value')
                else:
                    self.assertIn('USAGE', done.stdout, 'gh took the next argument as a value')
        # every short letter maps to the long flag of the same meaning
        for letter, name in module.API_SHORT_TO_LONG.items():
            self.assertIn(letter, module.API_SHORT_VALUE)
            self.assertIn(name, module.API_LONG_VALUE)
        self.assertEqual(set(module.API_SHORT_TO_LONG), module.API_SHORT_VALUE)

    def test_gh_reads_an_equals_after_a_short_flag_as_part_of_the_value_not_the_flag(self):
        gh, env, temp = self.real_gh()
        done = subprocess.run([gh, 'api', 'graphql', '-f', 'query=x', '-F=x=@' + str(temp / 'missing-file')], env=env,
                              capture_output=True, text=True, timeout=60, cwd=temp, check=False)
        self.assertIn('missing-file', done.stderr)  # gh opened the file: the leading = was dropped, so the @ was read
        self.assertIn('no such file', done.stderr)


if __name__ == '__main__':
    unittest.main()
