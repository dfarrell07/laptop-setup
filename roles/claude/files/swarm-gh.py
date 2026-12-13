#!/usr/bin/env -S python3 -I
"""swarm-gh: the real gh, read-only, with the swarm's read-only GitHub token (docs/agent-config.md § "Review agents' GitHub token").

  swarm-gh pr view 123 --repo OWNER/REPO       any allowed read form; arguments pass through to gh
  swarm-gh --check                             exit 0 token works, 1 missing or invalid, 75 GitHub unreachable

The token is read from ~/.config/laptop-setup/swarm/gh-review-token (make gh-review-token puts it in the vault, the
agents chunk writes it there). It reaches gh only through a hosts.yml (mode 0600) in a fresh private config directory
that exists for one call and is removed after it, also on SIGTERM, SIGINT and SIGHUP: never in an environment variable,
so gh's children (git, a browser, a pager, gojq's $ENV) and /proc/PID/environ never see it. gh runs with a short
allowlisted environment, so the user's gh login, keyring and aliases are never used. Only read forms are allowed (see
READ and api_args); everything else exits 2 without running gh. The token is also scrubbed from gh's output, as a last
guard. Output is collected and then printed, so a long-running gh (--watch) shows nothing until it ends.
"""
import os
import pwd
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

# Where the real gh lives (never PATH: this wrapper is itself on PATH, and a PATH entry an agent controls would get the token).
REAL_GH_CANDIDATES = ('/usr/bin/gh', '/usr/local/bin/gh', '/opt/homebrew/bin/gh', '/home/linuxbrew/.linuxbrew/bin/gh')
HOST = 'github.com'
URL_HOSTS = ('github.com', 'api.github.com')
# The account's real home (not $HOME, which the caller controls); tests replace this line in a copy
HOME = pwd.getpwuid(os.getuid()).pw_dir
TOKEN_RE = re.compile(r'^github_pat_[A-Za-z0-9_]{20,300}$')
TIMEOUT = 600
PREFIX = 'swarm-gh-'

READ = {
    'pr': {'view', 'list', 'diff', 'checks', 'status'},
    'issue': {'view', 'list'},
    'repo': {'view', 'list'},
    'run': {'list', 'view'},
    'release': {'list', 'view'},
    'search': {'prs', 'issues', 'repos', 'code', 'commits'},
}
NEVER = {'auth', 'config', 'extension', 'alias', 'secret', 'ssh-key', 'gpg-key', 'codespace'}
# gojq (gh --jq/-q) and Go templates (--template/-t) can reach the environment and the program's inputs: refuse any value
# that names them. The token is not in the environment, so this is defence in depth.
# Short flags that always take a value, so what follows them in a cluster (-HAccept: web) is theirs and is not scanned.
# -R, -q and -t are handled on their own.
SHORT_VALUE_LETTERS = 'HXfFpLSsaAlBmdU'
BLOCKED_HEADERS = {'authorization', 'proxy-authorization', 'host', 'x-method-override'}
JQ_FORBIDDEN = re.compile(r'\$ENV|\benv\b|\binputs?\b|\$__loc__|\$__prog_args|\bgetpath\b|\binput_filename\b', re.I)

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


def check_url(value):
    """Only https://github.com or https://api.github.com (port 443 or none, no user info): http would send the token in
    clear, another port or host is not GitHub."""
    if re.search(r'[\s\x00-\x1f\x7f\\]', value):
        refuse('that URL is not allowed')
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        refuse('that URL is not allowed')
    if (parts.scheme.lower() != 'https' or port not in (None, 443) or '@' in parts.netloc
            or (parts.hostname or '') not in URL_HOSTS):
        refuse(f'only https://{HOST} URLs are allowed')


def is_url(value):
    return re.match(r'^[A-Za-z][A-Za-z0-9+.-]*:(//|\\)', value) is not None


def check_repo_value(value, strict=True):
    """A value for -R/--repo (strict) or a positional: a URL, HOST/OWNER/REPO or OWNER/REPO. Only github.com is a host.
    Strict also refuses anything else with three or more parts; a positional is checked only when its first part looks
    like a host (a dot, a port or a bracket), so search terms and paths are not refused."""
    if is_url(value):
        check_url(value)
        return
    parts = value.split('/')
    host_like = bool(re.search(r'[.:\[\]@]', parts[0]))
    if len(parts) == 1:
        if strict and host_like and value.lower() != HOST:
            refuse(f'only {HOST} is allowed (repository host)')
        return
    if len(parts) == 2:
        if strict and host_like:  # an owner name has no dot, colon, bracket or @: this is a host
            refuse(f'only {HOST} is allowed (repository host)')
        return
    if strict or host_like:
        if len(parts) != 3 or parts[0].lower() != HOST:
            refuse(f'only {HOST} is allowed (repository host)')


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
        if header in BLOCKED_HEADERS or header.startswith('x-http-method'):
            refuse('that gh api header is not allowed')
    elif name in ('field', 'raw-field'):
        key, eq, text = value.partition('=')
        if not eq:
            refuse('gh api fields must be key=value')
        fields.append((key, text))


def check_expression(value, flag):
    if JQ_FORBIDDEN.search(value):
        refuse(f'{flag} may not use env, $ENV, input, getpath or the program arguments')


def check_flags(args):
    """Flags that open a browser, run an expression or name a repository, wherever they stand (long, short, attached or
    clustered). The value of any other short flag is skipped, so -HAccept: web is not a -w."""
    run_list = args[:2] == ['run', 'list']  # there -w is --workflow, elsewhere it is --web
    for position, arg in enumerate(args):
        following = args[position + 1] if position + 1 < len(args) else ''
        if arg == '--':
            break
        if arg.startswith('--'):
            name, eq, value = arg[2:].partition('=')
            if name == 'web':
                refuse('--web would open a browser')
            if name in ('jq', 'template'):
                check_expression(value if eq else following, '--' + name)
            if name == 'repo':
                check_repo_value(value if eq else following)
        elif len(arg) > 1 and arg[0] == '-' and not arg[1].isdigit():
            cluster = arg[1:]
            for place, letter in enumerate(cluster):
                rest = cluster[place + 1:]
                if letter == 'R':  # -R OWNER/REPO, -ROWNER/REPO or -R=OWNER/REPO
                    check_repo_value((rest[1:] if rest.startswith('=') else rest) or following)
                    break
                if letter in 'qt':
                    check_expression(rest or following, '-' + letter)
                    break
                if letter in SHORT_VALUE_LETTERS:
                    break
                if letter == 'w' and not run_list:
                    refuse('-w would open a browser')


def check_args(args):
    """Return None when args is an allowed read form of gh, else raise Refused."""
    if not args:
        refuse('no command')
    check_flags(args)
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
        elif is_url(arg):
            check_url(arg)
        elif first != 'api' and not arg.startswith('-') and not re.search(r'\s', arg):
            check_repo_value(arg, strict=False)
    if first == 'api':
        api_args(args[1:])
    elif first in READ:
        if len(args) < 2 or args[1] not in READ[first]:
            refuse(f'gh {first} {args[1] if len(args) > 1 else ""}'.rstrip() + ' is not an allowed read form')
    else:
        refuse(f'gh {first} is not an allowed read form')


def read_token():
    """The token, or a reason it cannot be used. Nothing is followed through a symlink and the file must be private."""
    directory = os.path.join(HOME, '.config/laptop-setup/swarm')
    path = os.path.join(directory, 'gh-review-token')
    try:
        for part in (os.path.dirname(os.path.dirname(directory)), os.path.dirname(directory), directory, path):
            if stat.S_ISLNK(os.lstat(part).st_mode):
                return None, 'a symlink is on the token path'
        parent = os.lstat(os.path.dirname(directory))
        if parent.st_uid != os.geteuid() or parent.st_mode & 0o022:
            return None, 'the laptop-setup config folder is not yours or is writable by others'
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


def runtime_base():
    """A private (0700, mine, not a symlink) folder for the per-call config directory: the user runtime dir, else the cache."""
    candidates = []
    runtime = os.environ.get('XDG_RUNTIME_DIR', '')
    if runtime.startswith('/'):
        candidates.append((runtime, False))  # the caller names it: never created, only used if it is already private
    candidates.append((os.path.join(HOME, '.cache/laptop-setup/swarm-gh'), True))
    for path, create in candidates:
        try:
            if create:
                os.makedirs(path, mode=0o700, exist_ok=True)
            info = os.lstat(path)
        except OSError:
            continue
        if stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077:
            return path
    return None


def sweep_stale(base):
    """Remove config directories a killed run (SIGKILL, power loss) left behind."""
    try:
        names = os.listdir(base)
    except OSError:
        return
    for name in names:
        path = os.path.join(base, name)
        try:
            info = os.lstat(path)
            if (name.startswith(PREFIX) and stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                    and time.time() - info.st_mtime > TIMEOUT + 300):
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


def write_private_config(base, token, host=HOST):
    """A fresh 0700 directory under base holding hosts.yml (0600, the token) and config.yml (version 1, which stops gh
    migrating the file: that calls the API and rewrites it). The token goes nowhere else: not the environment."""
    config_dir = tempfile.mkdtemp(prefix=PREFIX, dir=base)  # mode 0700
    try:
        files = {'hosts.yml': f'{host}:\n    oauth_token: {token}\n    git_protocol: https\n',
                 'config.yml': 'version: "1"\n'}
        for name, text in files.items():
            fd = os.open(os.path.join(config_dir, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w') as handle:
                handle.write(text)
    except BaseException:
        shutil.rmtree(config_dir, ignore_errors=True)
        raise
    return config_dir


def child_env(gh, config_dir):
    """A short allowlisted environment: no token, no LD_*, GIT_*, BROWSER, PAGER, PYTHON*, SSH_*, XDG_* or caller GH_*."""
    path = ['/usr/bin', '/bin']
    if os.path.dirname(gh) not in path:
        path.append(os.path.dirname(gh))
    return {'PATH': ':'.join(path), 'HOME': HOME, 'LANG': os.environ.get('LANG') or 'C.UTF-8',
            'TERM': os.environ.get('TERM') or 'dumb', 'GH_CONFIG_DIR': config_dir, 'GH_HOST': HOST,
            'GH_PROMPT_DISABLED': '1', 'GH_NO_UPDATE_NOTIFIER': '1', 'GH_NO_EXTENSION_UPDATE_NOTIFIER': '1',
            'GH_SPINNER_DISABLED': '1', 'GH_PAGER': 'cat', 'NO_COLOR': '1'}


def stop_on_signal(number, _frame):
    raise SystemExit(128 + number)  # unwinds through the finally that removes the config directory


def run_gh(gh, args, token):
    base = runtime_base()
    if base is None:
        return 2, b'', b'swarm-gh: no private folder for the config (XDG_RUNTIME_DIR or ~/.cache)\n'
    sweep_stale(base)
    old = {number: signal.signal(number, stop_on_signal) for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    config_dir = None
    try:
        config_dir = write_private_config(base, token)
        try:
            done = subprocess.run([gh] + args, env=child_env(gh, config_dir), stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=TIMEOUT, check=False)
        except subprocess.TimeoutExpired:
            return 124, b'', b'swarm-gh: gh timed out\n'
        except OSError:
            return 2, b'', b'swarm-gh: gh could not be run\n'
    finally:
        if config_dir:
            shutil.rmtree(config_dir, ignore_errors=True)
        for number, handler in old.items():
            signal.signal(number, handler)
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
