#!/usr/bin/env -S python3 -I
"""swarm-gh: the real gh, read-only, with the swarm's read-only GitHub token (docs/agent-config.md § "Review agents' GitHub token").

  swarm-gh pr view 123 --repo OWNER/REPO       any allowed read form; arguments pass through to gh
  swarm-gh --check                             exit 0 token works, 1 missing or invalid, 75 GitHub unreachable

The token is read from ~/.config/laptop-setup/gh-review/gh-review-token (make gh-review-token puts it in the vault, the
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
TOKEN_DIR = '.config/laptop-setup/gh-review'  # its own folder: never agent_swarm_dir, which fleet-sign owns and empties

READ = {
    'pr': {'view', 'list', 'diff', 'checks', 'status'},
    'issue': {'view', 'list'},
    'repo': {'view', 'list'},
    'run': {'list', 'view'},
    'release': {'list', 'view'},
    'search': {'prs', 'issues', 'repos', 'code', 'commits'},
}
NEVER = {'auth', 'config', 'extension', 'alias', 'secret', 'ssh-key', 'gpg-key', 'codespace'}
# Every flag of each allowed read form (from gh 2.x --help): short/long, with a trailing = when it takes a value. A flag that
# is not listed is refused, so a form this wrapper does not positively understand never reaches gh.
READ_FLAGS = {
    'pr view': 'c/comments q/jq= /json= t/template= w/web /help R/repo=',
    'pr list': (
        '/app= a/assignee= A/author= B/base= d/draft H/head= q/jq= /json= l/label= L/limit= S/search= '
        's/state= t/template= w/web /help R/repo='
    ),
    'pr diff': '/allow-escape-sequences /color= e/exclude= /name-only /patch w/web /help R/repo=',
    'pr checks': '/fail-fast i/interval= q/jq= /json= /required t/template= /watch w/web /help R/repo=',
    'pr status': 'c/conflict-status q/jq= /json= t/template= /help R/repo=',
    'issue view': 'c/comments q/jq= /json= t/template= w/web /help R/repo=',
    'issue list': (
        '/app= a/assignee= A/author= q/jq= /json= l/label= L/limit= /mention= m/milestone= S/search= s/state= '
        't/template= /type= w/web /help R/repo='
    ),
    'repo view': 'b/branch= q/jq= /json= t/template= w/web /help',
    'repo list': (
        '/archived /fork q/jq= /json= l/language= L/limit= /no-archived /source t/template= /topic= '
        '/visibility= /help'
    ),
    'run list': (
        'a/all b/branch= c/commit= /created= e/event= q/jq= /json= L/limit= s/status= t/template= u/user= '
        'w/workflow= /help R/repo='
    ),
    'run view': (
        'a/attempt= /exit-status j/job= q/jq= /json= /log /log-failed t/template= v/verbose w/web /help '
        'R/repo='
    ),
    'release list': '/exclude-drafts /exclude-pre-releases q/jq= /json= L/limit= O/order= t/template= /help R/repo=',
    'release view': 'q/jq= /json= t/template= w/web /help R/repo=',
    'search prs': (
        '/app= /archived /assignee= /author= B/base= /checks= /closed= /commenter= /comments= /created= '
        '/draft H/head= /interactions= /involves= q/jq= /json= /label= /language= L/limit= /locked /match= '
        '/mentions= /merged /merged-at= /milestone= /no-assignee /no-label /no-milestone /no-project /order= '
        '/owner= /project= /reactions= R/repo= /review= /review-requested= /reviewed-by= /sort= /state= '
        '/team-mentions= t/template= /updated= /visibility= w/web /help'
    ),
    'search issues': (
        '/app= /archived /assignee= /author= /closed= /commenter= /comments= /created= /include-prs '
        '/interactions= /involves= q/jq= /json= /label= /language= L/limit= /locked /match= /mentions= '
        '/milestone= /no-assignee /no-label /no-milestone /no-project /order= /owner= /project= /reactions= '
        'R/repo= /sort= /state= /team-mentions= t/template= /updated= /visibility= w/web /help'
    ),
    'search repos': (
        '/archived /created= /followers= /forks= /good-first-issues= /help-wanted-issues= /include-forks= '
        'q/jq= /json= /language= /license= L/limit= /match= /number-topics= /order= /owner= /size= /sort= '
        '/stars= t/template= /topic= /updated= /visibility= w/web /help'
    ),
    'search code': (
        '/extension= /filename= q/jq= /json= /language= L/limit= /match= /owner= R/repo= /size= t/template= '
        'w/web /help'
    ),
    'search commits': (
        '/author= /author-date= /author-email= /author-name= /committer= /committer-date= /committer-email= '
        '/committer-name= /hash= q/jq= /json= L/limit= /merge /order= /owner= /parent= R/repo= /sort= '
        't/template= /tree= /visibility= w/web /help'
    ),
}
# gojq (gh --jq/-q) and Go templates (--template/-t) can reach the environment and the program's inputs: refuse any value
# that names them. The token is not in the environment, so this is defence in depth.
BLOCKED_HEADERS = {'authorization', 'proxy-authorization', 'host', 'x-method-override'}
JQ_FORBIDDEN = re.compile(r'\$ENV|\benv\b|\binputs?\b|\$__loc__|\$__prog_args|\bgetpath\b|\binput_filename\b', re.I)

# gh fills {owner}, {repo}, {branch} and :owner, :repo, :branch in an endpoint and in -F values after this check, from the
# git remote of the folder it runs in (a caller's remote can be named anything, percent-decoded), so none may reach it.
# re.A: Go's \b is ASCII-only, so :owneré is still :owner to gh, but a Unicode \b would not see it.
PLACEHOLDER_ANY = re.compile(r'\{[A-Za-z_]+\}|:(?:owner|repo|branch)\b', re.I | re.A)
PLACEHOLDER_NAMED = re.compile(r'\{(?:owner|repo|branch)\}|:(?:owner|repo|branch)\b', re.I | re.A)
# GraphQL ignores whitespace, commas, a BOM and #comments before the first token: a query is then { or the word query.
GRAPHQL_QUERY_START = re.compile(r'(?:[ \t\r\n,\ufeff]|#[^\r\n]*)*(?:\{|query(?![0-9A-Za-z_]))')

# gh api flags: the ones that take a value (short letter or long name) and the plain ones
API_SHORT_VALUE = set('XHfFqtp')
API_SHORT_PLAIN = set('i')
API_LONG_VALUE = {'method', 'header', 'field', 'raw-field', 'input', 'hostname', 'jq', 'template', 'preview'}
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


OWNER_REPO = re.compile(r'^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+\Z')


def check_repo_value(value):
    """A repository: OWNER/REPO, github.com/OWNER/REPO or a github.com URL. Nothing else names a repository."""
    if is_url(value):
        check_url(value)
        return
    parts = value.split('/')
    if len(parts) == 3 and parts[0].lower() == HOST:
        parts = parts[1:]
    if not OWNER_REPO.match('/'.join(parts)):
        refuse(f'only OWNER/REPO or a {HOST} URL is allowed (repository)')


def api_args(args):
    """Parse gh api's arguments; allow GET and the one POST gh needs for a GraphQL query."""
    endpoint = []
    fields = []
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if arg == '--':
            refuse("'--' is not allowed")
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
            if value.startswith('='):  # pflag: -H=x is the value x
                value = value[1:]
            elif not value:
                if i >= len(args):
                    refuse(f'gh api flag -{letter} needs a value')
                value = args[i]
                i += 1
            api_flag(API_SHORT_TO_LONG[letter], value, fields)
            break
    if len(endpoint) != 1:
        refuse('gh api needs exactly one endpoint')
    if PLACEHOLDER_ANY.search(endpoint[0]):
        refuse('gh api placeholders ({owner}, :repo, ...) are not allowed: gh fills them from the git remote of the folder')
    graphql = endpoint[0].strip('/').lower() == 'graphql'
    if fields and not graphql:
        refuse('gh api with fields would be a write: only GET is allowed')
    if graphql:
        for key, value, magic in fields:
            if magic and PLACEHOLDER_ANY.search(key + '=' + value):
                refuse('gh api placeholders ({owner}, :repo, ...) are not allowed in -F fields')
            if not magic and PLACEHOLDER_NAMED.search(key + '=' + value):
                refuse('gh api placeholders ({owner}, :repo, ...) are not allowed')
            if magic and key.partition('[')[0] == 'query':
                refuse('the graphql query must be given with -f: -F values are rewritten by gh before they are sent')
        queries = [value for key, value, _ in fields if key == 'query']
        if not queries:
            refuse('graphql needs a query field')
        for value in queries:
            if 'mutation' in value.lower():
                refuse('graphql mutations are not allowed')
            if not GRAPHQL_QUERY_START.match(value):
                refuse('a graphql query must start with { or query')
        for _, value, _ in fields:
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
    elif name in ('jq', 'template'):
        check_expression(value, '--' + name)
    elif name in ('field', 'raw-field'):
        key, eq, text = value.partition('=')
        if not eq:
            refuse('gh api fields must be key=value')
        fields.append((key, text, name == 'field'))


def check_expression(value, flag):
    if JQ_FORBIDDEN.search(value):
        refuse(f'{flag} may not use env, $ENV, input, getpath or the program arguments')


def read_flag_value(name, value):
    if name == 'web':
        refuse('--web is not allowed (a browser)')
    if name in ('jq', 'template'):
        check_expression(value, '--' + name)
    if name == 'repo':
        check_repo_value(value)


def read_flags(command, rest):
    """Parse the arguments after `gh PR VIEW` and the like against that form's flag table the way pflag does (long, short,
    clustered, attached, =); return the positionals and whether a repository flag was given. An unknown flag or letter,
    or '--', is refused."""
    repo_given = []

    def read_flag(name, value):
        repo_given.append(name == 'repo')
        read_flag_value(name, value)

    table = {}
    for token in READ_FLAGS[command].split():
        short, _, name = token.partition('/')
        table[name.rstrip('=')] = (short, name.endswith('='))
    shorts = {short: name for name, (short, _) in table.items() if short}
    positionals = []
    i = 0
    while i < len(rest):
        arg = rest[i]
        i += 1
        if arg == '--':
            refuse("'--' is not allowed")
        if arg == '-' or not arg.startswith('-'):
            positionals.append(arg)
            continue
        if arg.startswith('--'):
            name, eq, value = arg[2:].partition('=')
            if name not in table:
                refuse(f'gh {command} flag --{name} is not allowed')
            if table[name][1]:
                if not eq:
                    if i >= len(rest):
                        refuse(f'gh {command} flag --{name} needs a value')
                    value = rest[i]
                    i += 1
            elif eq and value not in ('true', 'false'):
                refuse(f'gh {command} flag --{name} takes no value')
            read_flag(name, value if table[name][1] else '')
            continue
        cluster = arg[1:]
        for place, letter in enumerate(cluster):
            if letter not in shorts:
                refuse(f'gh {command} flag -{letter} is not allowed')
            name = shorts[letter]
            attached = cluster[place + 1:]
            equals = attached.startswith('=')
            if equals:
                attached = attached[1:]
            if table[name][1]:
                if equals or attached:
                    value = attached
                elif i < len(rest):
                    value = rest[i]
                    i += 1
                else:
                    refuse(f'gh {command} flag -{letter} needs a value')
                read_flag(name, value)
                break
            read_flag(name, '')
            if equals:
                if attached not in ('true', 'false'):
                    refuse(f'gh {command} flag -{letter} takes no value')
                break
    return positionals, any(repo_given)


def check_args(args):
    """Return None when args is an allowed read form of gh, else raise Refused."""
    if not args:
        refuse('no command')
    first = args[0]
    if first.startswith('-'):
        refuse('give a gh command first')
    if first in NEVER:
        refuse(f'gh {first} is not allowed')
    for arg in args:
        if is_url(arg):
            check_url(arg)
    if first == 'api':
        api_args(args[1:])
        return
    if first not in READ:
        refuse(f'gh {first} is not an allowed read form')
    if len(args) < 2 or args[1] not in READ[first]:
        refuse(f'gh {first} {args[1] if len(args) > 1 else ""}'.rstrip() + ' is not an allowed read form')
    positionals, repo_given = read_flags(f'{first} {args[1]}', args[2:])
    if first == 'repo' and args[1] == 'view':
        if len(positionals) != 1:
            refuse('gh repo view takes one repository: OWNER/REPO')
        check_repo_value(positionals[0])
    elif first in ('pr', 'issue', 'run', 'release') and not repo_given:
        # without -R gh reads the repository from the git remote of the folder it runs in; the caller's remote is not trusted
        if not (first in ('pr', 'issue') and args[1] in ('view', 'diff', 'checks') and positionals and is_url(positionals[0])):
            refuse(f'gh {first} {args[1]} needs -R OWNER/REPO (or a github.com URL for pr and issue)')


def read_token():
    """The token, or a reason it cannot be used. Nothing is followed through a symlink and the file must be private."""
    directory = os.path.join(HOME, TOKEN_DIR)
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
    """The folder for the per-call config directory: the private token folder itself (0700, mine, not a symlink), which
    every agent deny rule already covers. Nothing outside it ever holds the token, not even for one call."""
    path = os.path.join(HOME, TOKEN_DIR)
    try:
        info = os.lstat(path)
    except OSError:
        return None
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
    """A short allowlisted environment: no token, no LD_*, GIT_*, BROWSER, PAGER, PYTHON*, SSH_*, caller XDG_* or caller GH_*."""
    path = ['/usr/bin', '/bin']
    if os.path.dirname(gh) not in path:
        path.append(os.path.dirname(gh))
    return {'PATH': ':'.join(path), 'HOME': HOME, 'LANG': os.environ.get('LANG') or 'C.UTF-8',
            'TERM': os.environ.get('TERM') or 'dumb', 'GH_CONFIG_DIR': config_dir, 'GH_HOST': HOST,
            'GH_PROMPT_DISABLED': '1', 'GH_NO_UPDATE_NOTIFIER': '1', 'GH_NO_EXTENSION_UPDATE_NOTIFIER': '1',
            'GH_SPINNER_DISABLED': '1', 'GH_PAGER': 'cat', 'NO_COLOR': '1',
            # gh caches run logs (run view --log) under the cache folder: here, so they go with the directory
            'XDG_CACHE_HOME': config_dir,
            # gh runs in the config directory, not the caller's folder (whose git config could run a hook or name any
            # remote); git must not climb out of it into a repository above the token folder either
            'GIT_CEILING_DIRECTORIES': os.path.dirname(config_dir)}


def stop_on_signal(number, _frame):
    raise SystemExit(128 + number)  # unwinds through the finally that removes the config directory


def run_gh(gh, args, token):
    base = runtime_base()
    if base is None:
        return 2, b'', b'swarm-gh: the token folder is not private\n'
    sweep_stale(base)
    old = {number: signal.signal(number, stop_on_signal) for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    config_dir = None
    try:
        config_dir = write_private_config(base, token)
        try:
            done = subprocess.run([gh] + args, env=child_env(gh, config_dir), stdin=subprocess.DEVNULL, cwd=config_dir,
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
