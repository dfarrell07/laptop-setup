#!/usr/bin/env python3
"""Noninteractive login health and serial, terminal-only recovery (stdlib; python3 -I safe)."""
import argparse
import base64
import configparser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import selectors
import shlex
import signal
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata

STATES = ('ok', 'missing', 'expiring', 'unknown')
CLAUDE_CLEAR = ('CLAUDE_CODE_USE_VERTEX', 'ANTHROPIC_VERTEX_PROJECT_ID', 'CLOUD_ML_REGION',
                'GOOGLE_APPLICATION_CREDENTIALS', 'GOOGLE_CLOUD_PROJECT', 'ANTHROPIC_BASE_URL',
                'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN',
                'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_FOUNDRY')
CODEX_CLEAR = ('OPENAI_API_KEY', 'CODEX_API_KEY', 'OPENAI_BASE_URL', 'OPENAI_ORG_ID', 'OPENAI_PROJECT_ID')


# detail of a row whose probe macOS refused: a fix cannot help, the app running the terminal needs access (docs/chrome.md)
PRIVACY_BLOCKED = ("macOS blocks the app running this terminal (Ghostty, Terminal, iTerm, ...) from Chrome's folder: "
                   "give that app Full Disk Access (docs/chrome.md), then run logins")
FIX_SHOWN = 100  # a longer fix command is not printed in a list: it is several lines of shell to the reader


class ProbeUnknown(Exception):
    """Only fixed, safe messages may cross the probe boundary."""


def kill_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:  # macOS answers EPERM for the group of a leader that has exited: that one is done
        if process.poll() is None:
            raise


def capture_until(process, timeout, stop_when):
    """Read both pipes without waiting for EOF from a long-lived vendor process."""
    output = {process.stdout: bytearray(), process.stderr: bytearray()}
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        for stream in output:
            selector.register(stream, selectors.EVENT_READ)
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, timeout)
            for key, _ in selector.select(remaining):
                chunk = os.read(key.fileobj.fileno(), 65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                output[key.fileobj].extend(chunk)
                if stop_when(output[key.fileobj].decode(errors='replace')):
                    kill_group(process)
                    process.wait(timeout=max(0, deadline - time.monotonic()))
                    return bytes(output[process.stdout]), bytes(output[process.stderr])
    process.wait(timeout=max(0, deadline - time.monotonic()))
    return bytes(output[process.stdout]), bytes(output[process.stderr])


def probe(argv, timeout=20, env=None, discard_stdout=False, input_data=None, stop_when=None):
    """Bound cleanup even when detached descendants keep the captured pipes open."""
    try:
        process = subprocess.Popen(argv, stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL if discard_stdout else subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=env, start_new_session=True)
    except FileNotFoundError:
        # Never echo tool arguments or raw output.
        raise ProbeUnknown('tool not installed: make packages') from None
    except OSError:
        raise ProbeUnknown('probe could not start') from None
    try:
        if stop_when:
            out, err = capture_until(process, timeout, stop_when)
        else:
            out, err = process.communicate(input=input_data, timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(process)
        # A descendant can escape the group with setsid(). Never drain its pipes to EOF.
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                stream.close()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        raise ProbeUnknown('probe timed out') from None
    finally:
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()
    return process.returncode, (out or b'').decode(errors='replace'), err.decode(errors='replace')


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('timezone required')
    return parsed


def expiry_state(expires, warn_days):
    left = int((expires - datetime.now(timezone.utc)).total_seconds())
    return ('missing' if left <= 0 else 'expiring' if left < warn_days * 86400 else 'ok'), left, ''


def auth_failure(kind, error):
    # Some CLIs append a login suggestion even when refreshing failed because the network is down.
    if kind == 'gh' and re.search(r'\btls\b|\bssl\b|\bx509\b|certificate|rate.?limit|\b403\b|\b429\b', error, re.I):
        return 'unknown', None, ''
    if re.search(r'timeout|timed out|connection|dial tcp|no such host|name resolution|name or service not known|'
                 r'\bdns\b|\bnetwork\b|\b5\d\d\b|server error|service unavailable', error, re.I):
        return 'unknown', None, ''
    patterns = {
        'oc': r'\bunauthorized\b|\b401\b|must be logged in|no token|no current context|'
              r'current.context (?:is not set|must exist in order to minify)',
        'gcloud-adc': r'reauth|invalid_grant|\blogin\b|default credentials were not found|could not find default credentials',
        'gh': r'not logged in|authentication|failed to log in|token[^\n]*\bis invalid\b|\b401\b|bad credentials',
        'acli': r'not authenticated|no credentials|\bunauthorized\b',
    }
    return ('missing' if re.search(patterns[kind], error, re.I) else 'unknown'), None, ''


def key_fingerprint(public_key):
    """SSH's SHA256 fingerprint over the public key blob, ignoring comments."""
    blob = base64.b64decode(public_key.split()[1], validate=True)
    return hashlib.sha256(blob).digest()


def require_unlocked_github_keyring(run):
    """gh and acli can request a GUI unlock with closed stdin. Inspect only the lock bit first."""
    if sys.platform != 'linux':
        return
    collection = '/org/freedesktop/secrets/aliases/default'
    interface = 'org.freedesktop.Secret.Collection'
    # GetAll, not Get: a new connection's first Get can abort gnome-keyring 50 (docs/logins.md). Both tools use it.
    queries = [(['busctl', '--user', 'call', 'org.freedesktop.secrets', collection, 'org.freedesktop.DBus.Properties',
                 'GetAll', 's', interface], '"Locked" b false', '"Locked" b true'),
               (['gdbus', 'call', '--session', '--dest', 'org.freedesktop.secrets', '--object-path', collection,
                 '--method', 'org.freedesktop.DBus.Properties.GetAll', interface], "'Locked': <false>", "'Locked': <true>")]
    for argv, unlocked, locked in queries:
        if not shutil.which(argv[0]):
            continue
        try:
            rc, output, _ = run(argv)
        except ProbeUnknown:
            continue
        if rc == 0:
            if locked in output:
                raise ProbeUnknown('keyring locked')
            if unlocked in output:
                return
    # Never let an inconclusive check fall through to a client's Unlock/Prompt calls.
    raise ProbeUnknown('keyring status unavailable')


def check_github_ssh(run):
    # Match github-ssh-keys.sh's authentication keys. The separate signing key cannot authenticate.
    directory = Path.home() / '.ssh'
    paths = [directory / 'id_ed25519_sk.pub', *sorted(directory.glob('id_ed25519_sk_backup*.pub'))]
    local = {key_fingerprint(path.read_text()) for path in paths if path.is_file()}
    rc, login, _ = run(['gh', 'api', '--hostname', 'github.com', 'user', '--jq', '.login'])
    login = login.strip()
    if rc or not re.fullmatch(r'[A-Za-z0-9-]+', login):
        return 'unknown', None, 'GitHub key registration unavailable'
    rc, output, _ = run(['gh', 'api', '--hostname', 'github.com', '--paginate', f'users/{login}/keys', '--jq', '.[].key'])
    if rc:
        return 'unknown', None, 'GitHub key registration unavailable'
    registered = {key_fingerprint(line) for line in output.splitlines() if line.strip()}
    return ('ok' if local & registered else 'missing'), None, ''


def check_github(run, env):
    # Text status hides the underlying error behind "Failed to log in", even for TLS/rate limits.
    # JSON omits tokens by default, but exits zero for per-account failures: inspect every state.
    rc, output, error = run(['gh', 'auth', 'status', '--json', 'hosts'], env=env)
    if rc:
        return auth_failure('gh', output + '\n' + error)
    hosts = json.loads(output)['hosts']
    if not isinstance(hosts, dict):
        raise ValueError
    states = []
    for accounts in hosts.values():
        if not isinstance(accounts, list):
            raise ValueError
        for account in accounts:
            state = account['state']
            states.append('ok' if state == 'success' else auth_failure('gh', account.get('error', ''))[0]
                          if state == 'error' else 'unknown')
    return ('unknown' if 'unknown' in states else 'missing' if not states or 'missing' in states else 'ok'), None, ''


def check_acli(args, run):
    rc, output, error = run(['acli', 'jira', 'auth', 'status'])
    # Status includes account details: inspect in memory and return only fixed messages.
    if rc or not re.search(r'^\s*(?:✓\s*)?Authenticated\s*$', output, re.M | re.I):
        return auth_failure('acli', output + '\n' + error)
    site = re.search(r'^\s*Site:\s*(\S+)\s*$', output, re.M | re.I)
    if not site:
        return 'unknown', None, 'status unrecognized'
    return ('ok', None, '') if site[1] == args['site'] else ('missing', None, 'different site')


def normalize_registry_key(key):
    """Match Podman's URL-form auth keys and Docker Hub host aliases, preserving plain namespaces."""
    stripped = key.removeprefix('http://').removeprefix('https://')
    if stripped != key:
        stripped = stripped.split('/', 1)[0]
    return 'index.docker.io' if stripped in ('docker.io', 'registry-1.docker.io') else stripped


def check_registry(registry, authfile=None):
    """Check local entry presence only; never resolve or execute credential helpers."""
    override = authfile or os.environ.get('REGISTRY_AUTH_FILE')
    if override:
        # An explicit authfile, like podman's --authfile, excludes default stores.
        paths = [Path(override)]
    else:
        paths = []
        runtime = os.environ.get('XDG_RUNTIME_DIR')
        if runtime:
            paths.append(Path(runtime) / 'containers/auth.json')
        config_home = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config')
        docker_config = Path(os.environ.get('DOCKER_CONFIG') or Path.home() / '.docker')
        paths.extend([config_home / 'containers/auth.json', docker_config / 'config.json'])
    for path in paths:
        try:
            with path.open() as stream:
                config = json.load(stream)
        except FileNotFoundError:
            continue
        auths = config.get('auths', {})
        helpers = config.get('credHelpers', {})
        if not isinstance(auths, dict) or not isinstance(helpers, dict):
            raise ValueError
        # Helpers take precedence even when Docker also writes an empty auths placeholder.
        if registry in helpers or config.get('credsStore'):
            return 'unknown', None, 'credential helper'
        # Iterate only keys: do not access, decode or copy credential values.
        if any(normalize_registry_key(key) == normalize_registry_key(registry) for key in auths):
            return 'ok', None, ''
        del config, auths, helpers
    return 'missing', None, ''


def check_machine_registry(args, run):
    """Root's podman inside the macOS podman machine; never starts the machine or reads credential values."""
    env = dict(os.environ, SSH_AUTH_SOCK='')  # podman uses the machine's own key
    if not env.get('TMPDIR'):
        # launchd leaves TMPDIR unset, but podman keeps the machine's runtime files under $TMPDIR/podman
        try:
            env['TMPDIR'] = subprocess.run(['getconf', 'DARWIN_USER_TEMP_DIR'], capture_output=True, text=True,
                                           stdin=subprocess.DEVNULL, timeout=5, check=True).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            pass
    machine = args['machine']
    rc, output, error = run(['podman', 'machine', 'inspect', '--format', '{{.State}}', machine], env=env)
    if rc:
        if 'does not exist' in error:
            return 'n/a', None, 'no podman machine'
        return 'unknown', None, 'podman machine state unavailable'
    if output.strip() != 'running':
        return 'unknown', None, 'podman machine not running'
    rc, output, error = run(['podman', 'machine', 'ssh', machine,
                             'sudo podman login --authfile /root/.config/containers/auth.json --get-login '
                     + shlex.quote(args['registry'])], env=env)
    if rc == 0 and output.strip():
        return 'ok', None, ''
    if re.search(r'not logged in', output + '\n' + error, re.I):
        return 'missing', None, ''
    return 'unknown', None, 'podman machine login status unavailable'


def check_oc(args, warn_days, run):
    if not shutil.which('oc'):
        raise ProbeUnknown('oc not installed: make packages')
    base = ['oc']
    if args.get('kubeconfig'):
        kubeconfig = os.environ.get(args.get('kubeconfig_env', '')) or args['kubeconfig']
        if not Path(kubeconfig).is_file():
            return 'missing', None, 'never logged in (no kubeconfig)'
        base += ['--kubeconfig', kubeconfig]
    # This is local and does not invoke credential helpers or contact the cluster.
    rc, output, error = run(base + ['config', 'view', '--minify', '-o', 'json'])
    if rc:
        return auth_failure('oc', output + '\n' + error)
    config = json.loads(output)
    server = config['clusters'][0]['cluster']['server']
    if args.get('server') and server.rstrip('/') != args['server'].rstrip('/'):
        return 'missing', None, 'different cluster'
    for item in config.get('users') or []:
        user = item.get('user') or {}
        if 'exec' in user or 'auth-provider' in user:
            return 'unknown', None, 'interactive credential helper'
    rc, output, error = run(base + ['whoami'])
    if rc:
        return auth_failure('oc', output + '\n' + error)
    for registry in args.get('registries', []):
        state, _, detail = check_registry(registry, args.get('authfile'))
        if state != 'ok':
            return state, None, detail or 'registry login missing'
    # The token and derived resource name stay in memory and the API request's stdin.
    try:
        rc, token, error = run(base + ['whoami', '-t'])
        if rc:
            return auth_failure('oc', token + '\n' + error)
        if not token.strip():
            return 'missing', None, 'no token'
        token = token.strip().removeprefix('sha256~')
        name = 'sha256~' + base64.urlsafe_b64encode(hashlib.sha256(token.encode()).digest()).decode().rstrip('=')
        del token
        request = json.dumps({'apiVersion': 'oauth.openshift.io/v1', 'kind': 'UserOAuthAccessToken',
                              'metadata': {'name': name}}).encode()
        del name
        rc, output, error = run(base + ['get', '-f', '-', '-o', 'json'], input_data=request)
        del request
        if rc:
            error = output + '\n' + error
            if auth_failure('oc', error)[0] == 'missing':
                return 'missing', None, ''
            if re.search(r'forbidden|\b403\b|not found|\b404\b|not allowed|access denied', error, re.I):
                return 'ok', None, 'expiry unknown'
            return 'unknown', None, 'expiry check unavailable'
        value = json.loads(output)
        if value.get('kind') == 'List':  # oc get -f - wraps even one object in a List
            items = value.get('items') or []
            if len(items) != 1:
                return 'ok', None, 'expiry unknown'
            value = items[0]
        seconds = int(value['expiresIn'])
        if seconds == 0:
            return 'ok', None, 'never expires'
        expires = timestamp(value['metadata']['creationTimestamp']) + timedelta(seconds=seconds)
        return expiry_state(expires, warn_days)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return 'ok', None, 'expiry unknown'


def agy_usage(text):
    """Recognize /usage's tab-separated pool, limit, percentage and ISO timestamp."""
    for match in re.finditer(r'^[^\t\r\n]+\t[^\t\r\n]+\t\d+%\t(\d{4}-\d{2}-\d{2}T[^\t\r\n]+)\r?$', text, re.M):
        try:
            timestamp(match[1])
        except ValueError:
            continue
        return True
    return False


AGY_BROWSER_STUB = '#!/bin/sh\nexit 1\n'


def agy_stub_dir():
    """One private folder of browser stand-ins, reused by every run: delayed vendor browser children must still find
    them after the probe, so they are never deleted, and a fresh folder per run piled up in the temp dir."""
    runtime = os.environ.get('XDG_RUNTIME_DIR', '')
    # $XDG_RUNTIME_DIR when it is a usable absolute path that exists (a stale one, kept in a tmux environment after
    # logout, is not); otherwise ~/.cache
    usable = os.path.isabs(runtime) and ':' not in runtime and os.path.isdir(runtime)
    base = Path(runtime) if usable else Path.home() / '.cache'
    try:
        if ':' in str(base) or not base.is_absolute():
            raise OSError('not usable on PATH')
        # Nobody else may swap the folder or anything above it, checked before anything is made: every directory up to
        # / (by its real path) is root's or ours and writable by no one else, or sticky (like /tmp, where only an
        # entry's owner can rename it), and the base itself is ours and writable by us alone. A missing ~/.cache is
        # made only once the home above it has passed.
        if not base.exists():
            home = base.parent.resolve(strict=True)
            for path in (home, *home.parents):
                info = path.lstat()
                if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid())
                        or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
                    raise OSError('a directory above it is not safe')
            base.mkdir(mode=0o700, exist_ok=True)
        base = base.resolve(strict=True)
        if ':' in str(base):  # the real path goes on PATH too
            raise OSError('not usable on PATH')
        for path in (base, *base.parents):
            info = path.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid())
                    or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
                raise OSError('a directory above it is not safe')
        info = base.lstat()
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise OSError('not a private base')
        directory = base / 'laptop-setup-logins-agy'
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError('not a private directory')
    except OSError:
        return Path(tempfile.mkdtemp(prefix='logins-agy-'))  # rare: a private folder of its own, as before
    return directory


def check_agy(args, run):
    directory = agy_stub_dir()
    for browser in ('xdg-open', 'open', 'sensible-browser', 'x-www-browser', 'www-browser', 'gnome-open', 'kde-open'):
        stub = directory / browser
        try:  # exact bytes: a CRLF copy would read the same as text, yet not run
            current = stub.read_bytes() if not stub.is_symlink() else None
        except OSError:
            current = None
        # replaced whole, and only when wrong: another run's child may start one now
        if current != AGY_BROWSER_STUB.encode() or not os.access(stub, os.X_OK):
            fd, temporary = tempfile.mkstemp(dir=directory, prefix='.stub-')
            try:
                with os.fdopen(fd, 'w') as handle:
                    handle.write(AGY_BROWSER_STUB)
                os.chmod(temporary, 0o700)
                os.replace(temporary, stub)
            except BaseException:
                Path(temporary).unlink(missing_ok=True)
                raise
    env = dict(os.environ)
    env.pop('DISPLAY', None)
    env.update(WAYLAND_DISPLAY='', BROWSER=str(directory / 'xdg-open'), PATH=str(directory) + ':' + env.get('PATH', ''))
    if args.get('isolated_keyring'):
        # like gper2: on Linux a null session bus keeps this home's login out of the desktop keyring the default home
        # uses; on macOS agy's file token store keeps it out of the one Keychain item every agy home would share
        if sys.platform == 'darwin':
            env['AGY_CLI_FORCE_FILE_TOKEN_STORAGE'] = '1'
        else:
            env['DBUS_SESSION_BUS_ADDRESS'] = 'unix:path=/dev/null'
    _, output, error = run(['agy', '--prompt=/usage', '--gemini_dir=' + args.get('config_dir', str(Path.home() / '.gemini')),
                            '--mode=plan'], env=env,
                           stop_when=lambda text: agy_usage(text) or 'Authentication required' in text)
    if 'Authentication required' in output + error:
        return 'missing', None, ''
    if agy_usage(output) or agy_usage(error):
        return 'ok', None, ''
    return 'unknown', None, 'login status unrecognized'


def claude_expiry(output, warn_days):
    """A claude.ai sign-in ends on its own date (loginExpiresAt), however much it is used; `claude auth status` exits 0
    until then. Only that date is kept from the answer, which also names the account."""
    try:
        return expiry_state(timestamp(json.loads(output)['loginExpiresAt']), warn_days)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return 'ok', None, ''


def check_chrome_profile(args):
    """Whether the Chrome profile agents use holds a signed-in Google account, of a work domain on a work machine when
    the settings file (written by the claude role for chrome-agents) names any. Reads that file, Local State and the
    profile's Preferences; addresses stay in memory. The claude.ai sign-in of the Claude in Chrome extension is not
    readable."""
    data_dir, settings_file = Path(args['data_dir']), Path(args['settings'])
    applications = [Path('/Applications'), Path.home() / 'Applications']  # macOS, for all users or this one
    installed = shutil.which('google-chrome') or any((folder / 'Google Chrome.app').is_dir() for folder in applications)
    if not settings_file.is_file() or not (data_dir.is_dir() or installed):
        return 'n/a', None, 'not set up'
    settings = json.loads(settings_file.read_text(encoding='utf-8'))
    try:
        cache = json.loads((data_dir / 'Local State').read_text(encoding='utf-8'))['profile']['info_cache']
    except FileNotFoundError:  # Chrome has not run yet
        return 'missing', None, 'no such Chrome profile'
    except PermissionError:  # macOS privacy (TCC) refuses a terminal Chrome's folder; no sign-in changes that
        return 'unknown', None, PRIVACY_BLOCKED
    matches = [key for key, info in cache.items() if info.get('name') == settings['profile_name']]
    if not matches and 'Agents' in cache:  # the directory chrome-agents creates
        matches = ['Agents']
    if not matches:
        return 'missing', None, 'no such Chrome profile'
    if len(matches) > 1 or matches[0] in ('.', '..') or '/' in matches[0]:
        return 'unknown', None, 'Chrome profile name is ambiguous'
    emails = [cache[matches[0]].get('user_name')]
    blocked = False
    try:
        preferences = json.loads((data_dir / matches[0] / 'Preferences').read_text(encoding='utf-8'))
        emails += [account.get('email') for account in preferences.get('account_info', [])]
        readable = True
    except PermissionError:
        readable, blocked = False, True
    except (OSError, ValueError, TypeError, AttributeError):
        readable = False
    found = {email.strip().lower().rpartition('@')[2] for email in emails if isinstance(email, str) and '@' in email}
    work = [domain.lower() for domain in settings['work_domains']]
    personal = settings['context'] == 'personal'
    # A work machine's profile holds a work account (any account while no domains are listed), a personal one does not
    fits = [domain for domain in found
            if not work or (domain in work or domain.endswith(tuple('.' + w for w in work))) != personal]
    if fits:
        return 'ok', None, ''
    if blocked:  # a fitting account in Local State alone is enough; with none, the refusal is the answer
        return 'unknown', None, PRIVACY_BLOCKED
    if not readable:
        return 'unknown', None, 'Chrome preferences unreadable'
    if not found:
        return 'missing', None, 'not signed in'
    return 'missing', None, 'no personal account signed in' if personal else 'no work account signed in'


def check(entry):
    args = entry.get('args', {})
    kind = entry['kind']
    warn_days = entry.get('warn_days', 5)

    def run(argv, **kwargs):
        return probe(argv, timeout=args.get('timeout', 20), **kwargs)

    try:
        config_dir = args.get('config_dir', str(Path.home() / '.gemini') if kind == 'agy' else None)
        if config_dir is not None and not Path(config_dir).is_dir():
            return 'n/a', None, 'not set up'
        if kind == 'keyring':
            # keyring-ctl is what unlocks it; the dotfiles role installs it only where it can work
            if args.get('control') and not Path(args['control']).is_file():
                return 'n/a', None, 'not set up'
            try:
                require_unlocked_github_keyring(run)
            except ProbeUnknown as error:
                if str(error) != 'keyring locked':
                    raise
                return 'missing', None, 'keyring locked'
            return 'ok', None, ''
        if kind in ('gh', 'github-ssh', 'acli'):
            require_unlocked_github_keyring(run)
        if kind == 'chrome-profile':
            return check_chrome_profile(args)
        if kind == 'oc':
            return check_oc(args, warn_days, run)
        if kind == 'github-ssh':
            return check_github_ssh(run)
        if kind == 'acli':
            return check_acli(args, run)
        if kind == 'podman-registry':
            return check_registry(args['registry'], args.get('authfile'))
        if kind == 'podman-machine-registry':
            return check_machine_registry(args, run)
        if kind == 'tailscale':
            rc, output, _ = run(['tailscale', 'status', '--json'])
            if rc:
                return 'unknown', None, 'VPN status unavailable'
            value = json.loads(output)
            backend = value.get('BackendState')
            if backend in ('NeedsLogin', 'Stopped', 'NeedsMachineAuth'):
                return 'missing', None, ''
            if backend != 'Running':
                return 'unknown', None, 'VPN status unrecognized'
            if not isinstance(value.get('Self'), dict):
                return 'unknown', None, 'node status unavailable'
            expiry = value['Self'].get('KeyExpiry')
            if not expiry or expiry.startswith('0001-01-01'):
                return 'ok', None, 'never expires'
            return expiry_state(timestamp(expiry), warn_days)
        if kind == 'netbird':
            rc, output, _ = run(['netbird', 'status'])
            if re.search(r'\b(NeedsLogin|SessionExpired|LoginFailed)\b', output):
                return 'missing', None, ''
            # Only the management connection says whether the login works; peer and relay lines vary on their own.
            management = re.search(r'^Management:\s*(\S+)', output, re.M)
            if rc == 0 and management and management.group(1) == 'Connected':
                return 'ok', None, ''
            if management and management.group(1) in ('Disconnected', 'Connecting'):
                return 'unknown', None, 'VPN connection unavailable'
            return 'unknown', None, 'VPN status unrecognized'
        if kind == 'agy':
            return check_agy(args, run)
        if kind == 'rclone' and entry['name'].startswith('drive-pull-'):
            # Local status checks scope and enrollment. Its exit code covers the whole listing, not this account.
            prefix = entry['name'][len('drive-pull-'):] + ': '
            rc, output, _ = run(['drive-pull', 'status', '--local'])
            lines = [line[len(prefix):] for line in output.splitlines() if line.startswith(prefix)]
            if not rc and len(lines) == 1:
                if lines[0] == 'token present (not checked with Drive)':
                    return 'ok', None, 'local grant only'
                if lines[0].startswith(('not set up (', 'not exactly one drive.readonly section:', 'not authorized (',
                                        'holds a token that drive-pull auth did not enrol here')):
                    return 'missing', None, 'no usable local read-only grant'
            return 'unknown', None, 'drive-pull local status unavailable or unrecognized'
        if kind == 'rclone':
            # Match drive-sync-auth: inspect grant presence only; never output the config or token.
            config = configparser.RawConfigParser()
            config.read(args['config'])
            present = config.has_option(args['remote'], 'token')
            return ('ok' if present else 'missing'), None, 'local grant presence only'
        env = dict(os.environ)
        if kind in ('claude', 'codex'):
            for variable in CLAUDE_CLEAR if kind == 'claude' else CODEX_CLEAR:
                env.pop(variable, None)
            variable = 'CLAUDE_CONFIG_DIR' if kind == 'claude' else 'CODEX_HOME'
            if args.get('config_dir') is None:
                env.pop(variable, None)
            else:
                env[variable] = args['config_dir']
            argv = ['claude', 'auth', 'status', '--json'] if kind == 'claude' else ['codex', 'login', 'status']
        elif kind == 'gcloud-adc':
            env.pop('GOOGLE_APPLICATION_CREDENTIALS', None)
            argv = ['gcloud', 'auth', 'application-default', 'print-access-token']
        elif kind == 'gh':
            return check_github(run, env)
        elif kind == 'command':
            argv = args['argv']
        else:
            return 'unknown', None, 'unsupported check kind'
        rc, output, error = run(argv, env=env, discard_stdout=kind == 'gcloud-adc')
        if rc and kind == 'gcloud-adc':
            return auth_failure(kind, output + '\n' + error)
        if not rc and kind == 'claude':
            return claude_expiry(output, warn_days)
        return ('ok' if rc == 0 else 'unknown' if rc == 75 else 'missing'), None, ''
    except ProbeUnknown as error:
        return 'unknown', None, str(error)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError, OverflowError, OSError, configparser.Error):
        return 'unknown', None, 'status unavailable or unrecognized'


def read_entries(path):
    entries = json.loads(path.read_text())
    if not isinstance(entries, list):
        raise ValueError
    names = set()
    unique = []
    for entry in entries:
        if not isinstance(entry, dict) or not re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*|drive-(?:pull|sync)-[a-z][a-z0-9-]{0,15}',
                                                      entry.get('name', '')):
            raise ValueError
        if entry['name'] in names:
            print(f"logins: skipping duplicate login name: {entry['name']}", file=sys.stderr)
            continue
        names.add(entry['name'])
        for field in ('title', 'kind', 'fix', 'lasts'):
            if not isinstance(entry.get(field), str) or not entry[field].strip():
                raise ValueError
            if any(ord(character) < 32 or ord(character) == 127 for character in entry[field]):
                raise ValueError
        for field in ('hint', 'needs', 'blocks'):
            value = entry.get(field, '')
            if not isinstance(value, str) or any(ord(character) < 32 or ord(character) == 127 for character in value):
                raise ValueError
        if (not isinstance(entry.get('args', {}), dict) or not isinstance(entry.get('refreshable'), bool)
                or not isinstance(entry.get('notify', False), bool)):
            raise ValueError
        for value in (entry.get('warn_days', 5), entry.get('args', {}).get('timeout', 20)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                raise ValueError
        unique.append(entry)
    return unique


def detach_browser(env, directory):
    """Give env an xdg-open (and $BROWSER) that starts the real one in its own session with its output discarded,
    and notes the session in directory/sessions. A browser that a login tool starts cold would otherwise inherit the
    terminal (its log lines look like a crash) and keep it. macOS `open` already starts browsers apart."""
    opener = shutil.which('xdg-open', path=env.get('PATH'))
    # Without a display the tools must see their opener fail, or they never print the sign-in link
    if not sys.platform.startswith('linux') or not opener or not (env.get('DISPLAY') or env.get('WAYLAND_DISPLAY')):
        return
    shim = directory / 'xdg-open'
    shim.write_text(f'''#!{sys.executable} -I
import os, subprocess, sys
env = dict(os.environ, PATH={env.get('PATH', os.defpath)!r})
if env.get('BROWSER') == {str(shim)!r}:
    del env['BROWSER']
process = subprocess.Popen([{opener!r}, *sys.argv[1:]], env=env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
with open({str(directory / 'sessions')!r}, 'a') as log:
    log.write(f'{{process.pid}}\\n')
''')
    shim.chmod(0o700)
    env['PATH'] = f"{directory}{os.pathsep}{env.get('PATH', os.defpath)}"
    env.setdefault('BROWSER', str(shim))


def session_processes(sessions):
    """{pid: parent pid} of our live processes in these sessions."""
    found = {}
    for entry in Path('/proc').glob('[0-9]*'):
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            fields = (entry / 'stat').read_text().rsplit(')', 1)[1].split()
        except OSError:
            continue
        if fields[0] != 'Z' and int(fields[3]) in sessions:
            found[int(entry.name)] = int(fields[1])
    return found


def browser_sessions(directory):
    try:
        return {int(line) for line in (directory / 'sessions').read_text().split()}
    except FileNotFoundError:
        return set()


def forget_ended_sessions(directory):
    """A session with nothing left in it must not be remembered: its number can be given out again."""
    sessions = browser_sessions(directory)
    if sessions:
        live = {session for session in sessions if session_processes({session})}
        (directory / 'sessions').write_text(''.join(f'{session}\n' for session in live))


def close_browsers(directory):
    """Close what the detached xdg-open started and left running. A browser that was already open took the URL and
    its starter exited, so it is never touched. SIGTERM goes from the top down: a wrapper shell does not pass it on,
    and a browser asked first ends its own children cleanly."""
    sessions = browser_sessions(directory)
    if not sessions or not session_processes(sessions):
        return
    print('\nClosing the browser relogin started.', flush=True)
    signalled = set()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        processes = session_processes(sessions)
        if not processes:
            return
        for pid, parent in processes.items():
            if parent not in processes and pid not in signalled:
                signalled.add(pid)
                try:
                    os.kill(pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass
        time.sleep(.2)
    print('relogin: the browser did not close; close it yourself')


def run_fixes(entries, rows, options, directory):
    repaired = False
    for index, entry in enumerate(entries):
        if repaired:
            rows[index] = row_for(entry)
        if rows[index]['state'] == 'n/a':
            continue
        if options.names:
            selected = entry['name'] in options.names
        else:
            selected = rows[index]['state'] in ('missing', 'expiring') or (options.all and entry['refreshable'])
        if not selected:
            continue
        if rows[index]['detail'] == PRIVACY_BLOCKED:
            print(f"\n{entry['name']}: {PRIVACY_BLOCKED}", flush=True)
            continue
        shown = fix_text(rows[index])
        print(f"\nRefreshing {entry['name']}: needs {rows[index]['needs']}" + (f"; runs {shown}" if shown else ''), flush=True)
        if entry.get('hint'):
            print(entry['hint'], flush=True)
        env = dict(os.environ)
        for variable in CLAUDE_CLEAR + CODEX_CLEAR:
            env.pop(variable, None)
        if entry['refreshable']:
            env['LAPTOP_LOGINS_REFRESH'] = '1'
        detach_browser(env, directory)
        # Ctrl-C reaches the whole terminal group: let the login tool end itself (and restore the terminal) while
        # relogin waits. A handler, unlike SIG_IGN, is not inherited by the tool.
        interrupted = []
        previous = signal.signal(signal.SIGINT, lambda *_: interrupted.append(True))
        rc = None  # stays None when the fix could not start
        try:
            rc = subprocess.run(['zsh', '-c', entry['fix']], env=env, check=False).returncode
            if interrupted or rc in (-signal.SIGINT, 128 + signal.SIGINT):
                print(f"\n{entry['name']}: interrupted, going on to the next login")
            elif rc:
                print(f"{entry['name']}: fix exited {rc}")
        except OSError:
            print(f"{entry['name']}: could not start fix (zsh installed?)")
        finally:
            signal.signal(signal.SIGINT, previous)
        forget_ended_sessions(directory)
        rows[index] = row_for(entry)
        repaired = True


# what a fix asks of the owner, unless the catalog entry says otherwise (owner-todo shows it)
DEFAULT_NEEDS = 'browser/SSO login'


def row_for(entry):
    state, left, detail = check(entry)
    return dict(name=entry['name'], title=entry['title'], state=state, left_seconds=left,
                fix=entry['fix'], lasts=entry['lasts'], detail=detail,
                needs=entry.get('needs', '').strip() or DEFAULT_NEEDS, blocks=entry.get('blocks', '').strip())


BRIEF_STALE_SECONDS = 6 * 3600  # the scheduler checks hourly
# todo-here takes only these (docs/todo-here.md); a catalog "needs" text maps onto them, anything else is typed in person
TODO_NEEDS = (('root password', 'root password'), ('yubikey', 'YubiKey touch'), ('browser', 'browser login'),
              ('sso', 'browser login'))
TODO_PREFIX = 'login-'
TODO_ACTIVE = ('missing', 'expiring', 'unknown')


def todo_needs(needs):
    lowered = needs.lower()
    return list(dict.fromkeys(name for key, name in TODO_NEEDS if key in lowered)) or ['in person']


def todo_id(name):
    """todo-here IDs are at most 48 slug characters: a long login name is cut and tagged with a hash of the whole name."""
    identifier = TODO_PREFIX + name
    if len(identifier) > 48:
        identifier = identifier[:41] + '-' + hashlib.sha256(name.encode()).hexdigest()[:6]
    return identifier


def todo_fields(row, plain=False):
    """Only catalog text goes into the item, never a probe's detail (which may quote a tool's output). The state text is
    coarse on purpose: an hourly countdown would make every run a change. plain=True is the fallback when todo-here
    refused the catalog's own text."""
    expired = row['left_seconds'] is not None and row['left_seconds'] <= 0
    what = f"Log in to {row['name'] if plain else row['title']} ({'expired' if expired else row['state']})"
    # the same command owner-todo shows for the row, so the two lists show each login once
    command = 'relogin ' + shlex.quote(row['name'])
    command = command if len(command) <= 400 else 'relogin'
    why = row['blocks'] or 'Agents and tools that use this login stop working until it is done.'
    if plain:
        why = 'Agents and tools that use this login stop working until it is done.'
    # todo-here stores NFC text; compare and send that form
    return tuple(unicodedata.normalize('NFC', text) for text in (what[:200], command, why[:400]))


def sync_todo(rows):
    """Add each login that needs the owner to this machine's todo-here list, clear the ones that no longer do.

    Idempotent: an item that already says the same is left alone, so its age stays true. An "unknown" login keeps its
    item and gets none new. todo-here is run with an argument list, never a shell; an item this tool did not add (its
    `by` is not "logins") is never replaced or cleared. The `login-` ID prefix is this tool's: ownership is read
    from one list, so another tool writing a `login-*` item in the milliseconds between that list and the add is not
    guarded against."""
    tool = shutil.which('todo-here') or str(Path.home() / '.local/bin/todo-here')

    def run(*argv):
        return subprocess.run([tool, *argv], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)

    try:
        listing = run('list', '--mine', '--json')
        if listing.returncode:
            raise OSError(listing.returncode)
        existing = {item['id']: item for item in json.loads(listing.stdout)['items']
                    if str(item.get('id', '')).startswith(TODO_PREFIX)}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print('logins: todo-here is unavailable on this machine (its spool is created by the agents chunk): '
              'no todo items written', file=sys.stderr)
        return False
    wanted = {todo_id(row['name']): row for row in rows if row['state'] in TODO_ACTIVE}
    failed = False
    # clear first: an item that is no longer needed frees one of the 100 places for a new one
    for identifier, item in sorted(existing.items()):
        if item.get('by') == 'logins' and identifier not in wanted:
            try:
                cleared = run('done', identifier).returncode == 0
            except (OSError, subprocess.SubprocessError):
                cleared = False
            if not cleared:
                print(f"logins: could not clear the todo-here item {identifier}", file=sys.stderr)
                failed = True
    for identifier, row in wanted.items():
        if row['state'] == 'unknown':
            continue  # not knowing is not a reason to ask the owner; an item already there stays
        item = existing.get(identifier)
        if item is not None and item.get('by') != 'logins':
            print(f"logins: the todo-here item {identifier} is not mine: left alone", file=sys.stderr)
            failed = True
            continue
        needs = todo_needs(row['needs'])
        stored = False
        for plain in (False, True):
            what, command, why = todo_fields(row, plain)
            if item is not None and (item.get('needs'), item.get('what'), item.get('command'), item.get('why')) == (
                    needs, what, command, why):
                stored = True
                break
            # --name=value: a value that starts with "-" is still its value
            try:
                added = run('add', identifier, '--needs', ','.join(needs), '--what=' + what, '--command=' + command,
                            '--why=' + why, '--by', 'logins')
            except (OSError, subprocess.SubprocessError):
                break  # todo-here itself did not run: the plain text would not help
            if added.returncode == 0:
                stored = True
                break
        if not stored:
            print(f"logins: could not add the todo-here item {identifier}", file=sys.stderr)
            failed = True
    return not failed


# A login whose catalog entry says `notify` also reaches the owner as a desktop notification: the todo-here and review
# lists only help when he looks at them, and an unnoticed sign-in end stopped every agent session for a week.
NOTIFY_SOON_SECONDS = 2 * 86400  # from here on the notice is urgent and repeats
NOTIFY_REPEAT_SECONDS = {1: None, 2: 12 * 3600, 3: 24 * 3600}  # per tier: None is once


def notify_tier(row, tracked):
    """1: expiring (the first warning, the entry's warn_days ahead), 2: under two days left, 3: ended (only for a login
    this check already warned about; one that was never working is the todo list's business), 0: nothing to say."""
    if row['state'] == 'expiring':
        return 2 if row['left_seconds'] is not None and row['left_seconds'] < NOTIFY_SOON_SECONDS else 1
    return 3 if row['state'] == 'missing' and tracked else 0


def notify_text(row, tier):
    """Catalog text and the time left only, never a probe's output."""
    left = row['left_seconds']
    if tier == 3:
        when = 'has ended'
    elif left is None:
        when = 'is about to end'
    else:
        days, hours = divmod(int(max(0, left) // 3600), 24)  # int: a float time left must not print "5.0 days"
        hours = hours if days else max(1, hours)  # under an hour left still says "1 hour", never 0
        when = f"ends in {days} day{'s' * (days != 1)}" if days else f"ends in {hours} hour{'s' * (hours != 1)}"
    return (f"{row['title']} login {when}"[:120],
            f"Renew it at a terminal: relogin {shlex.quote(row['name'])}. "
            f"{row['blocks'] or 'Agents that use it stop working until then.'}"[:300])


def send_notification(title, body, urgent):
    """A desktop notification; False when none could be shown (no notifier, no session). Argument lists only."""
    if sys.platform == 'darwin':
        argv = ['osascript', '-e', 'on run argv', '-e', 'display notification (item 1 of argv) with title (item 2 of argv)',
                '-e', 'end run', body, title]
    else:
        argv = ['notify-send', '-a', 'logins', '-u', 'critical' if urgent else 'normal', '--', title, body]
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def sync_notifications(entries, rows, now=None):
    """Tell the owner about each `notify` login that is expiring: once when the warning window opens, every 12 hours
    under two days, daily once it has ended, until a check finds it working. What was told when is kept in
    logins-notified.json beside the status file (a notice that could not be shown is tried again at the next check)."""
    now = time.time() if now is None else now
    watched = {entry['name'] for entry in entries if entry.get('notify')}
    path = status_directory() / 'logins-notified.json'
    try:
        record = json.loads(path.read_text()) if path.is_file() else {}  # not a pipe, which would block the read
        if not isinstance(record, dict):
            raise ValueError
    except (OSError, ValueError):
        record = {}

    def sound(seen):  # a hand-edited or torn record must not stop the hourly run, or silence a login
        return (isinstance(seen, dict) and isinstance(seen.get('tier'), int) and not isinstance(seen['tier'], bool)
                and 0 <= seen['tier'] <= 3 and isinstance(seen.get('at'), (int, float)) and not isinstance(seen['at'], bool)
                and seen['at'] >= 0)
    # a clock stepped back leaves a time after now: keep the tier, as if it was sent just now
    stored = {name: seen for name, seen in record.items() if sound(seen)}
    record = {name: {**seen, 'at': min(seen['at'], now)} for name, seen in stored.items()}
    states = {row['name']: row['state'] for row in rows}
    new = {name: seen for name, seen in record.items() if name in watched and states.get(name) != 'n/a'}
    for name in watched:  # a working login is tracked, so that its end is reported even when no warning came first
        if states.get(name) == 'ok':
            new[name] = {'tier': 0, 'at': 0}
    for row in rows:
        if row['name'] not in watched:
            continue
        seen = new.get(row['name'], {})
        tier = notify_tier(row, row['name'] in new)
        last_tier, last_at = seen.get('tier', 0), seen.get('at', 0)
        repeat = NOTIFY_REPEAT_SECONDS.get(tier)
        if tier and (tier > last_tier or (repeat is not None and now - last_at >= repeat)):
            title, body = notify_text(row, tier)
            if send_notification(title, body, tier > 1):
                new[row['name']] = {'tier': tier, 'at': int(now)}
            elif row['name'] not in new:
                new[row['name']] = {'tier': 0, 'at': 0}  # tracked, so that its end is still reported
    if new != stored:
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor, temporary = tempfile.mkstemp(prefix='.logins-notified-', dir=path.parent)
            try:
                with os.fdopen(descriptor, 'w') as stream:
                    stream.write(json.dumps(new, indent=2) + '\n')
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        except OSError:
            print('logins: could not write the notification record (the notice repeats at each check until it can)', file=sys.stderr)


REVIEW_SECONDS = 300  # all of one run's calls: the scheduled unit has its own limit
REVIEW_NEEDS = {'root password': 'root', 'YubiKey touch': 'touch', 'browser login': 'browser', 'in person': 'in-person'}


def review_item(row, host, now):
    """The review-list item for one login (docs/agent-review.md): catalog text only, as in todo_fields."""
    name = row['name']
    command = 'relogin ' + shlex.quote(name)
    title, why = (unicodedata.normalize('NFC', text) for text in (
        row['title'], row['blocks'] or 'Agents and tools that use this login stop working until it is done.'))
    return {'id': f"{review_prefix(name, host)}{now:%Y%m%d%H%M%S}", 'kind': 'step',
            'title': f"Log in to {title[:60]} on {host}",
            'needs': [REVIEW_NEEDS[need] for need in todo_needs(row['needs'])],
            'ready_evidence': f"{review_mark(host)} {name} {row['state']}.",
            'context': f"The scheduled login check on {host} found this login {row['state']}. Until it is renewed: {why[:300]} "
                       f"Run `{command}` at a terminal on {host}. The item closes itself once a later check finds it working.",
            'options': [{'what': f"Run `{command}` on {host}", 'cost': 'a few minutes to sign in',
                         'risk': 'none beyond an ordinary sign-in'}],
            'recommendation': f"Run `{command}` on {host}.", 'cost_to_decide': 5,
            'recheck_by': (now + timedelta(days=7)).date().isoformat()}


def review_mark(host):
    """How an item's ready_evidence starts when this check on this machine wrote it: only such an item is closed."""
    return f'The login check on {host} found'


def review_host():
    """This machine's part of an item ID: no hyphen, so no machine's prefix covers another's (desk, desk-work)."""
    name = socket.gethostname()
    if sys.platform == 'darwin':
        try:  # a Mac's host name can follow the network; this one stays
            name = subprocess.run(['/usr/sbin/scutil', '--get', 'LocalHostName'], capture_output=True, text=True,
                                  timeout=10, check=True).stdout.strip() or name
        except (OSError, subprocess.SubprocessError):
            pass
    return re.sub(r'[^a-z0-9]+', '', name.split('.')[0].lower())[:18] or 'host'


def review_prefix(name, host):
    """The start of a login's item IDs on this machine. A closed ID is never used again, so each time ends in its minute."""
    if len(name) > 24:
        name = name[:17] + '-' + hashlib.sha256(name.encode()).hexdigest()[:6]
    return f'login-{host}-{name}-'


def sync_review(rows):
    """Keep the owner's review list (agent-review, shared by all machines) in step with this machine's logins: add one that
    needs the owner, close this machine's item once it works or leaves the catalog. An open item is left alone until its
    recheck date passes, so an hourly run writes nothing; one the owner declined is not offered again. Best effort: todo-here is the list that must work, and this one may not be set up."""
    tool = shutil.which('agent-review') or str(Path.home() / '.local/bin/agent-review')
    host = review_host()
    now = datetime.now(timezone.utc)
    deadline = time.monotonic() + REVIEW_SECONDS

    def run(*argv, payload=None):
        left = deadline - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(tool, REVIEW_SECONDS)
        return subprocess.run([tool, *argv], input=payload or '', capture_output=True, text=True, timeout=min(60, left))

    try:
        listing = run('list', '--all', '--json')
        if listing.returncode:
            return
        mine = re.compile(f'login-{host}-(.+)-[0-9]{{14}}')
        items, declined = {}, set()
        for item in json.loads(listing.stdout):
            match = mine.fullmatch(str(item['id']))
            fields = item['fields']
            if not (match and fields['kind'] == 'step' and str(fields['ready_evidence']).startswith(review_mark(host))):
                continue
            if not item['closed']:
                items.setdefault(match[1], {})[item['id']] = str(fields['recheck_by'])
            elif item['closed']['outcome'] == 'declined':
                declined.add(match[1])
        states = {}
        for row in rows:
            key = review_prefix(row['name'], host)[len(f'login-{host}-'):-1]
            states[key] = row['state']
            if row['state'] not in ('missing', 'expiring'):
                continue
            item = review_item(row, host, now)
            if key in items:
                identifier, recheck = next(iter(items[key].items()))
                if recheck >= now.date().isoformat():
                    continue
                item['id'] = identifier  # past its date: renewed in place, or the list shows it as unverified
            elif key in declined:
                continue
            if run('add', payload=json.dumps(item)).returncode:
                print(f"logins: the review list did not take {row['name']}", file=sys.stderr)
        for key, identifiers in items.items():
            state = states.get(key, 'n/a')
            if state not in ('ok', 'n/a'):
                continue
            outcome, note = (('done', f'The login check on {host} finds it working.') if state == 'ok' else
                             ('superseded', f'The login is no longer checked on {host}.'))
            for identifier in identifiers:
                run('resolve', identifier, '--outcome', outcome, '--note=' + note)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print('logins: the review list was not updated', file=sys.stderr)


def report(rows):
    return {'checked_at': datetime.now(timezone.utc).isoformat(timespec='seconds'), 'logins': rows,
            'summary': {state: sum(row['state'] == state for row in rows) for state in STATES}}


def status_directory():
    return Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache') / 'laptop-setup'


def brief_line(entries, now=None):
    """For a session's start, from the last scheduled check (no probe runs): what the owner must log in to again, or ''.
    Only the catalog's own names are printed, whatever the status file holds."""
    now = now or datetime.now(timezone.utc)
    try:
        path = status_directory() / 'logins-status.json'
        if not path.is_file():  # reading a FIFO would hold the session's start
            raise OSError
        result = json.loads(path.read_text())
        age = (now - datetime.fromisoformat(result['checked_at'])).total_seconds()
        states = {row['name']: row['state'] for row in result['logins']}
        due = [entry['name'] for entry in entries if states.get(entry['name']) in ('missing', 'expiring')]
    except (OSError, ValueError, KeyError, TypeError):
        return 'logins: no readable check on this machine yet, so which logins need the owner is not known.'
    lines = []
    if due:
        lines.append(f"logins: the owner must log in again: {', '.join(due)}. Tell them once: `relogin NAME` at a terminal "
                     'on this machine.')
    if age > BRIEF_STALE_SECONDS:
        lines.append(f'(The last check is {int(age // 3600)} h old.)' if due else
                     f'logins: the last check is {int(age // 3600)} h old.')
    return ' '.join(lines)


def lines_text(entries, now=None):
    """One line per login the last check says needs the owner: `NAME expires in N days: run relogin NAME`, `NAME has expired` or
    `NAME needs a login`. An empty list means the check was read and nothing is expiring; None means there is no readable check
    (missing, corrupt or not a regular file, or a bad `checked_at`), which callers must not treat as "all fine". No probe runs."""
    now = now or datetime.now(timezone.utc)
    try:
        path = status_directory() / 'logins-status.json'
        if not path.is_file():
            return None
        result = json.loads(path.read_text())
        age = (now - datetime.fromisoformat(result['checked_at'])).total_seconds()
        age = max(0, age)  # a check stamped in the future says nothing about the time left
        rows = {row['name']: row for row in result['logins']}
        out = []
        for entry in entries:
            row = rows.get(entry['name'])
            if not row:
                continue
            left = row.get('left_seconds')
            left = None if left is None or not math.isfinite(left) else left - age
            soon = left is not None and left < entry.get('warn_days', 5) * 86400  # the check may be older than the window opening
            if row['state'] not in ('missing', 'expiring') and not (row['state'] == 'ok' and soon):
                continue
            if left is None:
                what = 'needs a login'
            elif left <= 0:
                what = 'has expired'
            elif left >= 2 * 86400:
                what = f'expires in {int(left // 86400)} days'
            else:
                hours = max(1, int(left // 3600))
                what = f"expires in {hours} hour{'s' * (hours != 1)}"
            out.append(f"{entry['name']} {what}: run relogin {entry['name']}")
        return out
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return None


def write_status(result):
    directory = status_directory()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Same-directory replacement: readers see either complete generation. mkstemp is always 0600.
    descriptor, temporary = tempfile.mkstemp(prefix='.logins-status-', dir=directory)
    try:
        with os.fdopen(descriptor, 'w') as stream:
            json.dump(result, stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, directory / 'logins-status.json')
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def fix_text(row):
    """The fix command when it is short enough to read in a list, else None."""
    fix = row['fix']
    return fix if len(fix) <= FIX_SHOWN and fix.isprintable() else None


def print_rows(rows, problems_only=False):
    """One line per login; the ones that need you add what the step asks for, what it blocks and how long it lasts."""
    for row in rows:
        needs_you = row['state'] not in ('ok', 'n/a')
        if problems_only and not needs_you:
            continue
        detail = row['detail']
        if row['left_seconds'] is not None:
            seconds = row['left_seconds']
            days, hours = divmod(max(0, seconds) // 3600, 24)
            detail = ('expired' if seconds <= 0 else f'{max(0, seconds) // 3600}h left'
                      if seconds < 2 * 86400 else f'{days}d {hours}h left')
        print(f"{row['name']}: {row['state']} — {row['title']}" + (f' ({detail})' if detail else ''))
        if needs_you:
            print(f"  needs: {row['needs']}")
            print(f"  lasts: {row['lasts']}")
            if row['blocks']:
                print(f"  blocks: {row['blocks']}")
            print(f"  fix: {fix_text(row) or 'relogin ' + row['name']}")
            print()


def main():
    relogin = Path(sys.argv[0]).name == 'relogin'
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=Path.home() / '.config/laptop-setup/logins.json')
    if not relogin:
        parser.add_argument('--json', action='store_true')
        parser.add_argument('--status-file', action='store_true')
        parser.add_argument('--brief', action='store_true',
                            help="the logins the last check says need you, one line, no probes (for a session's start)")
        parser.add_argument('--lines', action='store_true',
                            help='one line per login the last check says needs you, with its time left; nothing when all is fine; '
                                 'exit 1 and no output when there is no readable check')
        parser.add_argument('--todo', action='store_true',
                            help="keep this machine's todo-here list in step: add a missing or expiring login, clear a good one")
    else:
        parser.set_defaults(json=False, status_file=False, todo=False, brief=False, lines=False)

        parser.add_argument('--all', action='store_true', help='also refresh healthy, refreshable entries')
        parser.add_argument('names', nargs='*', help='explicit names force their fixes, in list order')
    options = parser.parse_args()
    if relogin and (not sys.stdin.isatty() or not sys.stdout.isatty()):
        print('relogin requires a real terminal on stdin and stdout', file=sys.stderr)
        return 2
    try:
        entries = read_entries(options.config)
    except (OSError, ValueError, TypeError):
        print('logins: configuration missing or invalid: make dotfiles', file=sys.stderr)
        return 2
    if options.lines:
        found = lines_text(entries)
        if found is None:
            print('logins: no readable check', file=sys.stderr)
            return 1
        for line in found:
            print(line)
        return 0
    if options.brief:
        line = brief_line(entries)
        if line:
            print(line)
        return 0
    if relogin:
        if set(options.names) - {entry['name'] for entry in entries}:
            parser.error('unknown login name (see logins)')
        if options.all and options.names:
            parser.error('--all and explicit names are mutually exclusive')
        if options.names:
            entries = [entry for entry in entries if entry['name'] in options.names]
    with ThreadPoolExecutor(max_workers=6) as workers:
        rows = list(workers.map(row_for, entries))
    if relogin:
        applicable = [row for row in rows if row['state'] != 'n/a']
        needing = [row for row in applicable if row['state'] != 'ok']
        print(f"{len(needing)} of {len(applicable)} logins need you" + ('; the others are ok.' if needing else '.'))
        print()
        print_rows(rows, problems_only=True)
        with tempfile.TemporaryDirectory(prefix='relogin-') as directory:
            try:
                run_fixes(entries, rows, options, Path(directory))
            finally:
                close_browsers(Path(directory))
        print('\nFinal login status:', flush=True)
    result = report(rows)
    if options.status_file or (relogin and not options.names):
        try:
            write_status(result)
        except OSError:
            print('logins: could not write status file', file=sys.stderr)
            return 2
    if options.todo:
        sync_todo(rows)
        sync_review(rows)  # --todo is never a named run, so every login is here
        sync_notifications(entries, rows)
    if options.json:
        print(json.dumps(result, indent=2))
    elif not options.status_file or relogin:
        print_rows(rows)
        print(', '.join(f'{count} {state}' for state, count in result['summary'].items()))
        failing = [row['name'] for row in rows if row['state'] not in ('ok', 'n/a')]
        if relogin and failing:
            print(f"NOT logged in: {', '.join(failing)}. Retry: relogin {' '.join(failing)}")
    return 0 if all(row['state'] in ('ok', 'n/a') for row in rows) else 1


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
