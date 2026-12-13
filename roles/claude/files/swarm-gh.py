#!/usr/bin/env python3
"""swarm-gh: the real gh, read-only, with the swarm's read-only GitHub token (docs/agent-config.md § "Review agents' GitHub token").

  swarm-gh pr view 123 --repo OWNER/REPO       any allowed read form; arguments pass through to gh
  swarm-gh --check                             exit 0 token works, 1 missing or invalid, 75 GitHub unreachable

The token is read from ~/.config/laptop-setup/swarm/gh-review-token (make gh-review-token puts it in the vault, the
agents chunk writes it there). It reaches only the gh child, in GH_TOKEN; gh's own config directory is a fresh empty
private one, so the keyring and the user's gh login are never used. Only read forms are allowed (see READ and api_args);
everything else exits 2 without running gh. The token is also scrubbed from gh's output, as a last guard. Output is
collected and then printed, so a long-running gh (--watch) shows nothing until it ends.
"""
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

# Where the real gh lives (never PATH: this wrapper is itself on PATH, and a PATH entry an agent controls would get the token).
REAL_GH_CANDIDATES = ('/usr/bin/gh', '/usr/local/bin/gh', '/opt/homebrew/bin/gh', '/home/linuxbrew/.linuxbrew/bin/gh')
HOST = 'github.com'
TOKEN_RE = re.compile(r'^github_pat_[A-Za-z0-9_]{20,300}$')
TIMEOUT = 600

READ = {
    'pr': {'view', 'list', 'diff', 'checks', 'status'},
    'issue': {'view', 'list'},
    'repo': {'view', 'list'},
    'run': {'list', 'view'},
    'release': {'list', 'view'},
    'search': {'prs', 'issues', 'repos', 'code', 'commits'},
}
NEVER = {'auth', 'config', 'extension', 'alias', 'secret', 'ssh-key', 'gpg-key', 'codespace'}

# gh api flags: the ones that take a value (short letter or long name) and the plain ones
API_SHORT_VALUE = set('XHfFqtp')
API_SHORT_PLAIN = set('i')
API_LONG_VALUE = {'method', 'header', 'field', 'raw-field', 'input', 'hostname', 'jq', 'template', 'cache', 'preview'}
API_LONG_PLAIN = {'include', 'paginate', 'silent', 'slurp', 'help'}
API_SHORT_TO_LONG = {'X': 'method', 'H': 'header', 'f': 'raw-field', 'F': 'field', 'q': 'jq', 't': 'template', 'p': 'preview'}


class Refused(Exception):
    pass


def refuse(reason):
    raise Refused(reason)


def check_host(value, what):
    if value.lower() != HOST:
        refuse(f'only {HOST} is allowed ({what})')


def check_repo_value(value):
    """HOST/OWNER/REPO names a host in its first part; OWNER/REPO does not."""
    parts = value.split('/')
    if len(parts) >= 3 and '.' in parts[0]:
        check_host(parts[0], 'repository host')


def api_args(args):
    """Parse gh api's arguments; allow GET and the one POST gh needs for a GraphQL query."""
    endpoint = []
    fields = []
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == '--':
            endpoint.extend(args[i:])
            break
        if not arg.startswith('-') or arg == '-':
            endpoint.append(arg)
            continue
        if arg.startswith('--'):
            name, eq, value = arg[2:].partition('=')
            if name in API_LONG_PLAIN and not eq:
                continue
            if name not in API_LONG_VALUE:
                refuse(f'gh api flag --{name} is not allowed')
            if not eq:
                if i >= len(args):
                    refuse(f'gh api flag --{name} needs a value')
                value = args[i]
                i += 1
            api_flag(name, value, fields)
            continue
        cluster = arg[1:]
        for position, letter in enumerate(cluster):
            if letter in API_SHORT_PLAIN:
                continue
            if letter not in API_SHORT_VALUE:
                refuse(f'gh api flag -{letter} is not allowed')
            value = cluster[position + 1:]
            if not value:
                if i >= len(args):
                    refuse(f'gh api flag -{letter} needs a value')
                value = args[i]
                i += 1
            api_flag(API_SHORT_TO_LONG[letter], value, fields)
            break
    if len(endpoint) != 1:
        refuse('gh api needs exactly one endpoint')
    graphql = endpoint[0].strip('/').lower() == 'graphql'
    if fields and not graphql:
        refuse('gh api with fields would be a write: only GET is allowed')
    if graphql:
        queries = [value for key, value in fields if key == 'query']
        if not queries:
            refuse('graphql needs a query field')
        for value in queries:
            if 'mutation' in value.lower():
                refuse('graphql mutations are not allowed')
        for _, value in fields:
            if value.startswith('@'):
                refuse('field values read from a file are not allowed')


def api_flag(name, value, fields):
    if name == 'method':
        if value.upper() != 'GET':
            refuse('gh api allows GET only')
    elif name == 'input':
        refuse('gh api --input is not allowed')
    elif name == 'hostname':
        check_host(value, '--hostname')
    elif name == 'header':
        header = value.partition(':')[0].strip().lower()
        if header == 'authorization' or header.startswith('x-http-method'):
            refuse('that gh api header is not allowed')
    elif name in ('field', 'raw-field'):
        key, eq, text = value.partition('=')
        if not eq:
            refuse('gh api fields must be key=value')
        fields.append((key, text))


def check_args(args):
    """Return None when args is an allowed read form of gh, else raise Refused."""
    if not args:
        refuse('no command')
    first = args[0]
    if first.startswith('-'):
        refuse('give a gh command first')
    if first in NEVER:
        refuse(f'gh {first} is not allowed')
    for position, arg in enumerate(args):
        if arg == '--verbose' or arg.startswith('--verbose='):
            refuse('--verbose is not allowed')
        if arg == '--hostname' and position + 1 < len(args):
            check_host(args[position + 1], '--hostname')
        elif arg.startswith('--hostname='):
            check_host(arg.partition('=')[2], '--hostname')
        elif arg in ('-R', '--repo') and position + 1 < len(args):
            check_repo_value(args[position + 1])
        elif arg.startswith('--repo='):
            check_repo_value(arg.partition('=')[2])
        elif re.match(r'^https?://', arg, re.I):
            if (urlsplit(arg).hostname or '').lower() not in (HOST, 'api.github.com', 'www.github.com'):
                refuse(f'only {HOST} URLs are allowed')
        elif first != 'api' and not arg.startswith('-'):
            check_repo_value(arg)
    if first == 'api':
        api_args(args[1:])
    elif first in READ:
        if len(args) < 2 or args[1] not in READ[first]:
            refuse(f'gh {first} {args[1] if len(args) > 1 else ""}'.rstrip() + ' is not an allowed read form')
    else:
        refuse(f'gh {first} is not an allowed read form')


def read_token():
    """The token, or a reason it cannot be used. Nothing is followed through a symlink and the file must be private."""
    directory = os.path.join(os.path.expanduser('~'), '.config/laptop-setup/swarm')
    path = os.path.join(directory, 'gh-review-token')
    try:
        for part in (os.path.dirname(directory), directory, path):
            if stat.S_ISLNK(os.lstat(part).st_mode):
                return None, 'a symlink is on the token path'
        folder = os.lstat(directory)
        if not stat.S_ISDIR(folder.st_mode) or folder.st_uid != os.geteuid() or folder.st_mode & 0o077:
            return None, 'the token folder is not private'
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None, 'no token file'
    except OSError:
        return None, 'the token file cannot be opened'
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            return None, 'the token file is not a regular file of yours'
        if info.st_mode & 0o077:
            return None, 'the token file is readable by others'
        data = handle.read(4096)
    token = data.decode('utf-8', 'replace').strip()
    if not token:
        return None, 'the token file is empty'
    if not TOKEN_RE.match(token):
        return None, 'the token file does not hold a fine-grained token'
    return token, ''


def real_gh():
    for candidate in REAL_GH_CANDIDATES:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def child_env(token, config_dir):
    env = {key: value for key, value in os.environ.items() if not key.startswith(('GH_', 'GITHUB_')) and key != 'DEBUG'}
    env.update({'GH_TOKEN': token, 'GH_CONFIG_DIR': config_dir, 'GH_HOST': HOST, 'GH_PROMPT_DISABLED': '1',
                'GH_NO_UPDATE_NOTIFIER': '1', 'GH_NO_EXTENSION_UPDATE_NOTIFIER': '1', 'GH_SPINNER_DISABLED': '1',
                'GH_PAGER': 'cat', 'NO_COLOR': '1'})
    return env


def run_gh(gh, args, token):
    config_dir = tempfile.mkdtemp(prefix='swarm-gh-')  # mode 0700, empty
    try:
        try:
            done = subprocess.run([gh] + args, env=child_env(token, config_dir), stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=TIMEOUT, check=False)
        except subprocess.TimeoutExpired:
            return 124, b'', b'swarm-gh: gh timed out\n'
        except OSError:
            return 2, b'', b'swarm-gh: gh could not be run\n'
    finally:
        shutil.rmtree(config_dir, ignore_errors=True)
    secret = token.encode()
    return done.returncode, done.stdout.replace(secret, b'***'), done.stderr.replace(secret, b'***')


def main(argv):
    args = argv[1:]
    check = args == ['--check']
    if check:
        args = ['api', 'rate_limit', '--jq', '.resources.core.limit']
    else:
        try:
            check_args(args)
        except Refused as error:
            print(f'swarm-gh: refused: {error}', file=sys.stderr)
            return 2
    token, reason = read_token()
    if token is None:
        print(f'swarm-gh: no usable token ({reason}): make gh-review-token, then make apply CHUNK=agents', file=sys.stderr)
        return 1 if check else 2
    gh = real_gh()
    if gh is None:
        print('swarm-gh: gh is not installed (make packages)', file=sys.stderr)
        return 75 if check else 2
    code, out, err = run_gh(gh, args, token)
    if check:
        if code == 0:
            return 0
        if re.search(rb'401|bad credentials|requires authentication', err, re.I):
            print('swarm-gh: the token is invalid or expired: make gh-review-token', file=sys.stderr)
            return 1
        print('swarm-gh: could not reach GitHub', file=sys.stderr)
        return 75
    sys.stdout.buffer.write(out)
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(err)
    sys.stderr.buffer.flush()
    return code


if __name__ == '__main__':
    sys.exit(main(sys.argv))
