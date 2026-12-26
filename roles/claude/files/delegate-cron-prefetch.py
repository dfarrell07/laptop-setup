"""Prefetch fetchers for delegate-cron (docs/delegate-cron.md § Prefetch): a read-only snapshot folder of PUBLIC GitHub data, built before a run.

A fetcher is a function fetch_<name>(env, params, state_dir, snap_root, task) -> Result. It never runs anything from the
fetched data, never puts the token in a child's argv or environment, and writes only below snap_root (0700/0600) and, for
the mirror, below state_dir/mirrors. Standard library only; Python 3.9 compatible.
"""
import datetime
import hashlib
import json
import os
import re
import select
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

REPO_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z')
BRANCH_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,99}\Z')
LABEL_RE = re.compile(r'[^\x00-\x1f\x7f]{1,50}\Z')
EXTRA_RE = re.compile(r'([A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9][A-Za-z0-9._-]{0,99})#([1-9][0-9]{0,8})\Z')
LOGIN_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}(\[bot\])?\Z')
SHA_RE = re.compile(r'[0-9a-f]{40}\Z')
ONE_WORD_RE = re.compile(r'\s*/(lgtm|verified|retest|approve|test|hold|cancel|ok-to-test)\b[^\n]*\Z', re.I)

HTTP_TIMEOUT = 30
GIT_TIMEOUT = 600
FETCH_TIMEOUT = 20  # the fetch of a checkout's GitHub main into our mirror at a run's start: slow or offline, the copy is of what the checkout has
MAX_PAGES = 30
MAX_JSON = 20 * 1024 * 1024
MAX_DIFF = 2 * 1024 * 1024
MAX_COMMENTS = 5 * 1024 * 1024
MAX_REPO_BYTES = 500 * 1024 * 1024
DEFAULT_SINCE_DAYS = 7
MAX_NAMED_EXTRA = 10


class FetchError(Exception):
    """A fetch that failed for a reason worth a `fetch-failed` outcome. Never carries response bodies.
    status: the HTTP code, 'timeout', or None."""
    status = None


class RateLimited(FetchError):
    """GitHub says wait: the task is `waiting`, not failed."""


class Env(object):
    """Where the data comes from. Production: api.github.com and https://github.com. Tests may point both at localhost
    and a local folder (the caller decides, and only under the test marker)."""

    def __init__(self, api_base='https://api.github.com', git_base='https://github.com', token=None, allow_file=False,
                 scratch_home=None, acli=None):
        self.acli = acli  # the Jira command line; None: ~/.local/bin/acli
        self.api_base = api_base.rstrip('/')
        self.git_base = git_base.rstrip('/')
        self.token = token
        self.allow_file = allow_file
        self.scratch_home = scratch_home  # an empty private folder used as HOME for git
        self.requests = 0
        self.deadline = None  # the tick's end on the monotonic clock, when there is a tick: a repack stays within it


class Item(object):
    """One piece of work: a snapshot folder and what to record once its run finished ok (commit ops)."""

    def __init__(self, name, path, commit=None, sort_key=None):
        self.name = name
        self.path = path
        self.commit = commit or []
        self.sort_key = sort_key


class Result(object):
    def __init__(self, items=None, note=''):
        self.items = items or []
        self.note = note  # why there is nothing to do, when items is empty


# ---- http ---------------------------------------------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def api_request(env, path, accept, body=None):
    """The request for api_base+path. The token goes only to api_base."""
    url = path if path.startswith(env.api_base + '/') else env.api_base + path
    if not url.startswith(env.api_base + '/'):
        raise FetchError('refusing a request outside the API host')
    headers = {'Accept': accept, 'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'delegate-cron'}
    if env.token:
        headers['Authorization'] = 'Bearer ' + env.token
    data = None
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    env.requests += 1
    return url, urllib.request.Request(url, data=data, headers=headers)


def http_error(exc, url, head):
    """RateLimited, or a FetchError that carries the status code."""
    if exc.code == 429 or (exc.code == 403 and (head.get('x-ratelimit-remaining') == '0' or 'retry-after' in head)):
        return RateLimited('rate limited')
    err = FetchError('HTTP %d for %s' % (exc.code, urllib.parse.urlsplit(url).path[:80]))
    err.status = exc.code
    return err


def transport_error(exc):
    err = FetchError('request failed (%s)' % type(exc).__name__)
    if 'timed out' in str(exc):
        err.status = 'timeout'
    return err


def api_get(env, path, accept='application/vnd.github+json', want='json', body=None):
    """GET api_base+path (POST of a JSON body when body is given). -> (parsed JSON or bytes, headers)."""
    url, request = api_request(env, path, accept, body)
    try:
        with _OPENER.open(request, timeout=HTTP_TIMEOUT) as response:
            body = response.read(MAX_JSON + 1)
            head = dict((k.lower(), v) for k, v in response.headers.items())
    except urllib.error.HTTPError as exc:
        raise http_error(exc, url, dict((k.lower(), v) for k, v in exc.headers.items()))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise transport_error(exc)
    if len(body) > MAX_JSON:
        raise FetchError('response over %d bytes' % MAX_JSON)
    if want == 'bytes':
        return body, head
    try:
        return json.loads(body.decode('utf-8')), head
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise FetchError('malformed JSON from %s' % urllib.parse.urlsplit(url).path[:80])


def api_pages(env, path, limit=None, stop=None):
    """All items of a paginated list endpoint, following Link rel=next on the API host only. stop(page) -> True ends the
    paging after that page (a list sorted by time can stop once it is past the window)."""
    out = []
    url = path + ('&' if '?' in path else '?') + 'per_page=100'
    for _page in range(MAX_PAGES):
        data, head = api_get(env, url)
        if not isinstance(data, list):
            raise FetchError('expected a list from %s' % path[:80])
        out.extend(data)
        if limit and len(out) >= limit:
            return out[:limit]
        if stop and stop(data):
            return out
        match = re.search(r'<([^>]+)>;\s*rel="next"', head.get('link', ''))
        if not match:
            return out
        url = match.group(1)
        if not url.startswith(env.api_base + '/'):
            raise FetchError('a next page on another host was refused')
    raise FetchError('more than %d pages' % MAX_PAGES)


# ---- git ----------------------------------------------------------------------------------------------------------------

def git(env, args, cwd=None, timeout=GIT_TIMEOUT, check=True, want_out=False, local=False, bare=False):
    """git with no user or system config, no hooks, no prompts, no submodules; only https for a remote. local=True: the
    command reads our own mirror folder, so the file transport is allowed for it (and for every command in tests).
    bare=True: cwd is a mirror, named to git as its git dir, so git never searches for a repository (one nested inside it)."""
    allowed = 'always' if (env.allow_file or local) else 'never'
    argv = ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'protocol.allow=never', '-c', 'protocol.https.allow=always',
            '-c', 'protocol.file.allow=' + allowed, '-c', 'submodule.recurse=false', '-c', 'core.fsmonitor=false', '-c', 'core.symlinks=false', '-c', 'gc.auto=0', '-c', 'fetch.unpackLimit=1', '-c', 'maintenance.auto=false',
            '-c', 'uploadpack.packObjectsHook=', '-c', 'advice.detachedHead=false', '-c', 'http.lowSpeedLimit=1000',
            '-c', 'http.lowSpeedTime=30'] + list(args)
    if bare:
        argv.insert(1, '--git-dir=' + os.path.abspath(cwd))
    environment = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': env.scratch_home or tempfile.gettempdir(),
                   'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0',
                   'GIT_ASKPASS': '/bin/false', 'SSH_ASKPASS': '/bin/false', 'LANG': 'C', 'LC_ALL': 'C',
                   'GIT_ATTR_NOSYSTEM': '1', 'GIT_SSH_COMMAND': '/bin/false', 'GIT_SSH': '/bin/false'}
    if bare:
        environment['GIT_DIR'] = os.path.abspath(cwd)
        environment['GIT_CEILING_DIRECTORIES'] = os.path.dirname(os.path.abspath(cwd))
    try:
        # its own process group: on a timeout the helpers git started (git-remote-https, pack-objects) die with it
        with subprocess.Popen(argv, cwd=cwd, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, start_new_session=True) as proc:
            try:
                out, err = proc.communicate(timeout=timeout)
            except BaseException:
                try:
                    os.killpg(proc.pid, 9)
                except OSError:
                    pass
                proc.communicate()
                raise
        run = subprocess.CompletedProcess(argv, proc.returncode, out, err)
    except (OSError, subprocess.SubprocessError) as exc:
        raise FetchError('git %s failed (%s)' % (args[0], type(exc).__name__))
    if check and run.returncode != 0:
        raise FetchError('git %s exited %d' % (args[0], run.returncode))
    if want_out:
        return run.returncode, run.stdout
    return run.returncode


def git_out(env, args, cwd=None, bare=False):
    code, out = git(env, args, cwd=cwd, want_out=True, bare=bare)
    return out.decode('utf-8', 'replace')


def mirror_path(state_dir, repo, folder='mirrors'):
    return os.path.join(state_dir, folder, repo.replace('/', '__') + '.git')


CHECKOUT_MIRRORS = 'mirrors-checkout'  # the checkout refresh's own full-depth mirrors: a folder of their own, no shared names
MIRROR_CONFIG_OK = {'core.repositoryformatversion', 'core.filemode', 'core.bare', 'core.logallrefupdates', 'core.ignorecase',
                    'core.precomposeunicode'}
# A lock this old is from a fetch that was killed. We hold the tick's lock, and a fetch that outlives a SIGKILLed scheduler
# is cut by http.lowSpeedLimit/lowSpeedTime within a minute or so of stalling, so after 600 s none is live.
LOCK_STALE_SECONDS = 600


def mirror_is_ours(env, path):
    """A mirror folder is used only when it is a plain folder of ours that nobody else can write to, with no link anywhere
    inside, a HEAD, the config git itself writes and no alternates; anything else is removed and made again."""
    try:
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            return False
        head = os.path.join(path, 'HEAD')
        if not stat.S_ISREG(os.lstat(head).st_mode):
            return False
        with open(head, 'rb') as handle:  # a symbolic ref or a commit: not "gitdir: ..." (git then refuses the folder)
            if not re.fullmatch(rb'(ref: refs/[^\s]{1,200}|[0-9a-f]{40})\n?', handle.read(257)):
                return False
        for extra in ('commondir', 'gitdir', 'objects/info/alternates', 'objects/info/http-alternates'):
            if os.path.lexists(os.path.join(path, *extra.split('/'))):  # each one points git at another repository's files
                return False
        def unreadable(exc):
            raise exc  # a folder that cannot be listed hides what is in it: the mirror is refused

        for base, dirs, files in os.walk(path, followlinks=False, onerror=unreadable):
            for name in dirs + files:
                mode = os.lstat(os.path.join(base, name)).st_mode
                if name == '.git' or not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):  # a bare mirror has no .git; no link or device
                    return False
        code, out = git(env, ['config', '--file', os.path.join(path, 'config'), '--list', '--name-only'], check=False,
                        want_out=True, local=True)
        return code == 0 and set(out.decode('utf-8', 'replace').split()) <= MIRROR_CONFIG_OK
    except (OSError, FetchError):
        return False


def discard_mirror(path):
    """Remove a mirror folder (or a link or file in its place): renamed away first, to a name of its own (so an older leftover
    that cannot be removed blocks nothing), so nothing reads it half removed. Removing the leftover is best effort."""
    base = os.path.basename(path)
    stem = base[:-4] if base.endswith('.git') else base
    gone = os.path.join(os.path.dirname(path), '.gone-%s.%s.git' % (stem, os.urandom(4).hex()))
    os.rename(path, gone)
    try:
        if os.path.isdir(gone) and not os.path.islink(gone):
            shutil.rmtree(gone)
        else:
            os.unlink(gone)
    except OSError:
        pass  # remove_old_leftovers tries again later


def remove_stale_locks(path, now=None):
    now = time.time() if now is None else now
    for base, dirs, files in os.walk(path):
        for name in files:
            if name.endswith('.lock'):
                full = os.path.join(base, name)
                try:
                    if now - os.lstat(full).st_mtime > LOCK_STALE_SECONDS:
                        os.unlink(full)
                except OSError:
                    pass


def has_refs(env, path):
    """Any ref at all, loose or packed (a failed retry must not remove a mirror that holds fetched refs)."""
    code, out = git(env, ['for-each-ref', '--count=1', '--format=%(refname)'], cwd=path, check=False, want_out=True, local=True, bare=True)
    return code != 0 or bool(out.strip())  # when git cannot say, keep it


GONE_RE = re.compile(r'[.]gone-[A-Za-z0-9][A-Za-z0-9-]{0,38}__[A-Za-z0-9._-]{1,120}[.]git')


def remove_old_leftovers(root):
    """A removal that crashed leaves .gone-<mirror name> beside the mirrors; once older than a stale lock none is being
    removed. Only such a name, a real folder: anything else is left alone. Best effort: one that cannot be removed is skipped."""
    now = time.time()
    try:
        names = os.listdir(root)
    except OSError:
        return
    for name in names:
        if not GONE_RE.fullmatch(name):
            continue
        full = os.path.join(root, name)
        try:
            info = os.lstat(full)
            if stat.S_ISDIR(info.st_mode) and now - info.st_mtime > LOCK_STALE_SECONDS:
                shutil.rmtree(full)
        except OSError:
            pass


# git's own temporary names: .tmp-<pid>-pack[-<hash>] with an extension once a repack has begun writing it
TMP_PACK_RE = re.compile(r'[.]tmp-([0-9]{1,9})-pack(?:-[0-9A-Za-z_-]{1,64})?(?:[.](?:pack|idx|rev|bitmap))?')


def process_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # not ours to signal: it exists
    return True


def partial_pack(name):
    """A pack a killed git left: a fetch's tmp_pack_*, or a repack's or index-pack's .tmp-<pid>-pack-* whose pid is gone."""
    if name.startswith('tmp_pack_'):
        return True
    found = TMP_PACK_RE.fullmatch(name)
    return found is not None and not process_alive(int(found.group(1)))


def remove_partial_packs(path, now=None, min_age=LOCK_STALE_SECONDS):
    """A fetch that was killed leaves its pack in objects/pack as tmp_pack_*. Only an old regular file, in a real folder:
    a young one may be a surviving git child's."""
    now = time.time() if now is None else now
    pack = os.path.join(path, 'objects', 'pack')
    try:
        if not stat.S_ISDIR(os.lstat(pack).st_mode):
            return
        for name in os.listdir(pack):
            full = os.path.join(pack, name)
            info = os.lstat(full)
            if (partial_pack(name) and stat.S_ISREG(info.st_mode) and now - info.st_mtime >= min_age):
                os.unlink(full)
    except OSError:
        pass


FIRST_BACKOFF = 3600  # after a failed first fetch of a mirror: no new first fetch for this long, doubling each failure
MAX_BACKOFF = 12 * 3600
REPACK_PACKS = 30  # gc.auto is off: more packs than this in a mirror are repacked after a fetch
REPACK_TIMEOUT = 300
REPACK_MIN_LEFT = 30  # seconds of the tick a repack needs at least


def backoff_path(path):
    return os.path.join(os.path.dirname(path), '.backoff-' + os.path.basename(path))


def read_backoff(path, now=None):
    """(fails, until) from the note, or None when it is absent or not a valid one: a plain small file of ours holding whole
    numbers in range (fails 1..10, until no further ahead than the longest backoff: a clock that went back voids it)."""
    now = time.time() if now is None else now
    try:
        note = backoff_path(path)
        info = os.lstat(note)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 512 or info.st_uid != os.geteuid():
            return None
        fd = os.open(note, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as handle:
            raw = json.load(handle)
        fails, until = raw['fails'], raw['until']
        if isinstance(fails, bool) or not isinstance(fails, int) or not 1 <= fails <= 10:
            return None
        if isinstance(until, bool) or not isinstance(until, (int, float)) or until != until or until in (float('inf'), float('-inf')):
            return None
        if until <= 0 or until > now + MAX_BACKOFF:
            return None
        return fails, float(until)
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return None


def first_fetch_backed_off(path, now=None):
    now = time.time() if now is None else now
    note = read_backoff(path, now)
    return note is not None and note[1] > now


def note_first_fetch_failed(path, now=None):
    now = time.time() if now is None else now
    old = read_backoff(path, now)
    fails = min((old[0] if old else 0) + 1, 10)
    until = now + min(MAX_BACKOFF, FIRST_BACKOFF * 2 ** (fails - 1))
    tmp = '%s.%s.tmp' % (backoff_path(path), os.urandom(4).hex())
    created = False
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        created = True
        with os.fdopen(fd, 'w') as handle:
            json.dump({'fails': fails, 'until': until}, handle)
        os.replace(tmp, backoff_path(path))
    except OSError:
        if created:  # only a file this call made
            try:
                os.unlink(tmp)
            except OSError:
                pass


REPACK_DEFAULT_LEFT = 60  # the time a repack gets when the tick's end is not known


def maybe_repack(env, path):
    """Pack a mirror that has grown many packs (gc.auto is off; every fetch is kept as a pack, fetch.unpackLimit=1, so the
    count sees all growth). The repack stays within the tick (env.deadline, monotonic; a short default without one) and is
    skipped when little is left; one that fails leaves no partial pack."""
    try:
        packs = [name for name in os.listdir(os.path.join(path, 'objects', 'pack')) if name.endswith('.pack')]
        if len(packs) <= REPACK_PACKS:
            return
        deadline = getattr(env, 'deadline', None)
        left = REPACK_DEFAULT_LEFT if deadline is None else int(deadline - time.monotonic())
        timeout = min(REPACK_TIMEOUT, left)
        if timeout < REPACK_MIN_LEFT:
            return
        try:
            code = git(env, ['repack', '-a', '-d', '-q'], cwd=path, check=False, timeout=timeout, local=True, bare=True)
        except FetchError:
            code = 1
        if code != 0:  # git() kills its whole process group on a timeout: nothing still writes
            remove_partial_packs(path, min_age=0)
    except (OSError, FetchError):
        pass


def ensure_mirror(env, state_dir, repo, refspecs, depth=None, timeout=GIT_TIMEOUT, folder='mirrors', first_timeout=None):
    """A cached bare mirror of repo, fetched for refspecs (a list). -> its path. folder: where under state_dir (the checkout
    refresh's full-depth mirrors have a folder of their own). first_timeout: the time allowed while the mirror has no
    refs/heads/main yet (its first, full fetch is the slow one); too little of it raises FetchError."""
    path = mirror_path(state_dir, repo, folder)
    root = os.path.dirname(path)
    try:
        try:
            rootinfo = os.lstat(root)  # a link (even a dangling one) or a folder of someone else's: nothing is removed or made
        except FileNotFoundError:
            os.makedirs(root, mode=0o700)
            rootinfo = os.lstat(root)
        if not stat.S_ISDIR(rootinfo.st_mode) or rootinfo.st_uid != os.geteuid():
            raise FetchError('the mirrors folder is not ours')
        remove_old_leftovers(root)
        if os.path.lexists(path) and not mirror_is_ours(env, path):
            discard_mirror(path)
    except OSError as exc:
        raise FetchError('the mirrors folder cannot be used (%s)' % type(exc).__name__)
    if not os.path.isdir(os.path.join(path, 'objects')):
        git(env, ['init', '--bare', '-q', path])
        try:
            os.chmod(path, 0o700)
        except OSError as exc:
            raise FetchError('the new mirror cannot be secured (%s)' % type(exc).__name__)
    remove_stale_locks(path)
    remove_partial_packs(path)  # left by an earlier fetch that was killed
    code = git(env, ['rev-parse', '--verify', '-q', 'refs/heads/main^{commit}'], cwd=path, check=False, want_out=True, local=True, bare=True)[0]
    url = '%s/%s.git' % (env.git_base, repo)
    argv = ['fetch', '-q', '--no-tags', '--no-recurse-submodules', '--force', url] + list(refspecs)
    if depth:
        argv.insert(1, '--depth=%d' % depth)
    first = code != 0 and first_timeout is not None
    ran = False
    try:
        if first:
            if first_fetch_backed_off(path):  # an earlier first fetch failed: not again every tick
                raise FetchError('a first fetch failed lately: not tried again yet')
            if first_timeout < 3 * timeout:
                raise FetchError('too little of the tick is left for a first fetch')
            timeout = first_timeout
        try:
            ran = True
            git(env, argv, cwd=path, timeout=timeout, bare=True)
        except FetchError:
            if first:
                note_first_fetch_failed(path)
            raise
    except FetchError:
        if ran:  # only after a fetch that ran and was killed (git() kills its whole process group): nothing still writes
            remove_partial_packs(path, min_age=0)
        if ran and not has_refs(env, path):  # a fetch that ran got nothing (private or missing origin); a skipped one removes nothing
            try:
                discard_mirror(path)
            except OSError:
                pass
        raise
    if first:
        try:
            os.unlink(backoff_path(path))
        except OSError:
            pass
    maybe_repack(env, path)
    return path


def dir_size(path):
    total = 0
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(base, name)).st_size
            except OSError:
                pass
    return total


def make_repo(env, mirror, dest, remote_url, checkout):
    """A full --no-hardlinks clone of the mirror at dest (the run's sandbox cannot read hardlinked objects), origin set to
    the GitHub URL, `checkout` (a branch name in the mirror) checked out as origin/<it>."""
    git(env, ['clone', '-q', '--no-hardlinks', '--no-checkout', '--no-tags', mirror, dest], local=True)
    git(env, ['remote', 'set-url', 'origin', remote_url], cwd=dest)
    git(env, ['checkout', '-q', '-B', checkout, 'origin/' + checkout], cwd=dest)
    if dir_size(dest) > MAX_REPO_BYTES:
        shutil.rmtree(dest, ignore_errors=True)
        raise FetchError('the clone is over %d MB' % (MAX_REPO_BYTES // 1048576))


def checkout_head(env, src):
    """The commit origin/main names in the local checkout src."""
    if not os.path.exists(os.path.join(src, '.git')):  # git would search the folders above
        raise FetchError('not a git checkout')
    top = git(env, ['rev-parse', '--show-toplevel'], cwd=src, want_out=True, local=True)[1].decode('utf-8', 'replace').strip()
    if os.path.realpath(top) != os.path.realpath(src):  # a broken or empty .git: git answered for a folder above
        raise FetchError('not the top of a git checkout')
    out = git(env, ['rev-parse', '--is-shallow-repository'], cwd=src, want_out=True, local=True)[1]
    if out.strip() != b'false':
        raise FetchError('the checkout is shallow: its copy would have a broken history (git fetch --unshallow)')
    code, out = git(env, ['rev-parse', '--verify', '-q', 'refs/remotes/origin/main^{commit}'], cwd=src, check=False,
                    want_out=True, local=True)
    head = out.decode('ascii', 'replace').strip()
    if code != 0 or not SHA_RE.match(head):
        raise FetchError('the checkout has no origin/main')
    return head


GITHUB_URL_RE = re.compile(r'(?:https)://github[.]com/([A-Za-z0-9][A-Za-z0-9-]{0,38}/(?![.])[A-Za-z0-9._-]{1,100}?)(\.git)?\Z')


def checkout_repo(env, src):
    """owner/name when the checkout's own origin is plainly https://github.com/owner/name(.git), else None. Reads only that one
    local config value: nothing in the checkout's config is run."""
    code, out = git(env, ['config', '--local', '--get', 'remote.origin.url'], cwd=src, check=False, want_out=True, local=True)
    match = GITHUB_URL_RE.match(out.decode('utf-8', 'replace').strip()) if code == 0 else None
    if not match or match.group(1).endswith('.git'):  # one .git is stripped; a name still ending in it is refused
        return None
    return match.group(1)


def refresh_main(env, src, state_dir, budget=None, repo=None):
    """Fetch main of the checkout's GitHub repository into our own mirror (never into the owner's checkout, whose config could
    name a command to run or a branch to move). Never fatal: not a plain GitHub origin, offline, slow (FETCH_TIMEOUT) or
    refused means no refresh. budget: seconds left of the tick, when there is one (a first full fetch is skipped when too
    little is left). repo: the owner/name the caller authorized the grant for: that repository is the one fetched, and a folder whose
    origin names another one now gets no refresh (the origin is not read a second time to choose what to fetch).
    -> (mirror path, commit) or None."""
    now = checkout_repo(env, src)
    if now is None or (repo is not None and now != repo):
        return None
    repo = repo or now
    try:
        first = GIT_TIMEOUT if budget is None else min(GIT_TIMEOUT, int(budget))
        mirror = ensure_mirror(env, state_dir, repo, ['+refs/heads/main:refs/heads/main'], timeout=FETCH_TIMEOUT,
                               folder=CHECKOUT_MIRRORS, first_timeout=first)
        if git(env, ['rev-parse', '--is-shallow-repository'], cwd=mirror, want_out=True, local=True, bare=True)[1].strip() != b'false':
            return None  # a depth-limited task shares this mirror: its copy would have a broken history
        head = git(env, ['rev-parse', '--verify', '-q', 'refs/heads/main^{commit}'], cwd=mirror, want_out=True, local=True, bare=True)[1]
    except FetchError:
        return None
    head = head.decode('ascii', 'replace').strip()
    return (mirror, head) if SHA_RE.match(head) else None


def copy_commit(env, source, head, parent):
    """A copy of commit head of the repository at source, as parent/head (made once). -> its path."""
    make_dir(parent)
    dest = os.path.join(parent, head)
    try:
        kind = os.lstat(dest).st_mode
    except FileNotFoundError:
        kind = None
    if kind is not None and not stat.S_ISDIR(kind):  # a link or a file under a commit's name: never followed, never touched
        raise FetchError('the copy folder is not a plain folder')
    if kind is None:
        tmp = tempfile.mkdtemp(prefix='.new-', dir=parent)
        try:
            git(env, ['init', '-q', tmp])
            # by the commit that was read, not the ref, which may have moved since (protocol v2 lets a source serve any commit it still has,
            # and a commit it no longer has fails the fetch): the copy holds that commit and its past only
            git(env, ['-c', 'protocol.version=2', 'fetch', '-q', '--no-tags', '--no-recurse-submodules', source,
                      '+%s:refs/remotes/origin/main' % head], cwd=tmp, local=True)
            git(env, ['checkout', '-q', '-B', 'main', head], cwd=tmp)
            os.unlink(os.path.join(tmp, '.git', 'FETCH_HEAD'))  # the source path
            shutil.rmtree(os.path.join(tmp, '.git', 'logs'))  # reflogs: the name and host git guessed
            if dir_size(tmp) > MAX_REPO_BYTES:
                raise FetchError('the copy is over %d MB' % (MAX_REPO_BYTES // 1048576))
            os.rename(tmp, dest)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    os.utime(dest)  # last use: what pruning goes by
    return dest


def checkout_snapshot(env, src, parent, state_dir=None, info=None, budget=None, repo=None):
    """A copy of origin/main of the local checkout src for a confined run to read: what is committed there and nothing else
    of the folder (no local config, untracked or ignored file, or unpushed branch). One copy per commit below parent,
    shared by the runs that start on it. With state_dir, main is first fetched from the checkout's GitHub origin into our own
    mirror there (refresh_main) and the copy is made from that; the checkout itself is only read. info (a dict, optional)
    gets 'refreshed': whether that worked (repo: the one repository it may be fetched from, see refresh_main); otherwise the copy is of the checkout's origin/main as it was.
    -> (its path, the commit)."""
    head = checkout_head(env, src)  # a folder that is no checkout fails before anything is fetched
    source, fresh = src, (refresh_main(env, src, state_dir, budget, repo) if state_dir else None)
    if fresh:
        try:
            dest = copy_commit(env, fresh[0], fresh[1], parent)
            source, head = fresh
        except FetchError:
            fresh = None  # the mirror could not be read: the checkout's own origin/main, as before
    if not fresh:
        dest = copy_commit(env, src, head, parent)
    if info is not None:
        info['refreshed'] = source != src
    os.utime(dest)  # last use: what pruning goes by
    return dest, head


# ---- files --------------------------------------------------------------------------------------------------------------

def make_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def write_file(path, data):
    if isinstance(data, str):
        data = data.encode('utf-8')
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as handle:
        handle.write(data)


def write_json(path, obj):
    write_file(path, json.dumps(obj, indent=1, sort_keys=True) + '\n')


def cap_bytes(data, limit, what):
    """data cut at the last whole line under limit, with a marker, and whether it was cut."""
    if len(data) <= limit:
        return data, False
    cut = data[:limit]
    cut = cut[:cut.rfind(b'\n') + 1] if b'\n' in cut else cut
    return cut + ('[TRUNCATED %s at %d bytes]\n' % (what, limit)).encode('ascii'), True


def parse_time(text):
    return datetime.datetime.strptime(text, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc)


def iso(dt):
    return dt.astimezone(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def utcnow():
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)


# ---- the state a fetcher reads: only what the last ok run committed ---------------------------------------------------------

def state_file(state_dir, rel):
    if not re.match(r'prefetch/[A-Za-z0-9._/-]{1,200}\.json\Z', rel) or '..' in rel.split('/'):
        raise FetchError('bad state name')
    return os.path.join(state_dir, rel)


def read_state(state_dir, rel):
    try:
        with open(state_file(state_dir, rel), 'rb') as handle:
            data = json.loads(handle.read(100000).decode('utf-8'))
    except (OSError, ValueError, UnicodeDecodeError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def cursor_tokens(text):
    """The keys on the `covered:` line of a run's cursor.txt (`<repo>#<n>@<head_sha>`, separated by blanks or commas)."""
    for line in (text or '').splitlines():
        if line.startswith('covered:'):
            return set(t for t in re.split(r'[\s,]+', line[len('covered:'):].strip()) if t)
    return set()


def key_tokens(key, folder=None):
    """The ways a cursor may write a pr_key's pull request: OWNER/REPO#N@head, REPO#N@head and OWNER__REPO#N@head, and
    FOLDER#N@head for the folder under prs/ that holds it. The updated time is never part of it: the head decides."""
    try:
        repo, rest = key.split('#', 1)
        number, head = rest.split('@', 2)[:2]
    except ValueError:
        return set()
    return set(['%s#%s@%s' % (name, number, head) for name in (repo, repo.split('/')[-1], repo.replace('/', '__'), folder) if name])


def is_covered(key, folder, tokens):
    """The cursor lists this pull request at its head. A key without a head (a related pull request comes from a search,
    which has none) is covered by any token for its repository and number."""
    if key_tokens(key, folder) & tokens:
        return True
    if '@@' in key:
        prefixes = set(t[:t.index('@') + 1] for t in key_tokens(key.replace('@@', '@x@', 1), folder))
        return any(t.startswith(p) for t in tokens for p in prefixes)
    return False


def apply_commit(env, state_dir, ops, covered=None):
    """Record what a finished ok run reviewed. ops: {'state': rel, 'data': {...}} and {'ref': repo, 'name': ref, 'sha': sha}.
    A state op whose data has `cover` (pull request keys) records only those that the run's cursor lists as covered
    (`covered`: its cursor_tokens, None when there is no cursor): a run that reviewed part of the snapshot saw only that part."""
    for op in ops:
        if 'state' in op:
            if 'cover' in op['data']:
                folders = op['data'].get('dir') if isinstance(op['data'].get('dir'), list) else []
                cover = [k for i, k in enumerate(op['data']['cover'])
                         if isinstance(k, str) and is_covered(k, folders[i] if i < len(folders) and isinstance(folders[i], str) else None,
                                                              covered or set())]
                keep = [k for k in op['data'].get('keys', []) if isinstance(k, str)]
                op = {'state': op['state'], 'data': {'keys': sorted(set(keep) | set(cover))[:200]}}
            path = state_file(state_dir, op['state'])
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            tmp = '%s.%d.tmp' % (path, os.getpid())
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'w') as handle:
                handle.write(json.dumps(op['data'], sort_keys=True))
            os.replace(tmp, path)
        elif 'ref' in op:
            if not SHA_RE.match(op['sha']) or not re.match(r'refs/delegate-cron/[A-Za-z0-9._/-]{1,100}\Z', op['name']):
                raise FetchError('bad ref commit')
            git(env, ['update-ref', op['name'], op['sha']], cwd=mirror_path(state_dir, op['ref']), check=False, bare=True)


def clean_ops(ops):
    """The commit ops read back from the state file, in a form apply_commit may act on, or None when anything is off
    (a state file is not trusted: a bad name or a big blob drops the whole list)."""
    if not isinstance(ops, list) or len(ops) > 40:
        return None
    out = []
    for op in ops:
        if not isinstance(op, dict):
            return None
        if set(op) == {'state', 'data'}:
            rel, data = op['state'], op['data']
            if not (isinstance(rel, str) and re.match(r'prefetch/[A-Za-z0-9._/-]{1,200}\.json\Z', rel)
                    and '..' not in rel.split('/') and isinstance(data, dict)):
                return None
            try:
                if len(json.dumps(data)) > 20000:
                    return None
            except (TypeError, ValueError):
                return None
            out.append({'state': rel, 'data': data})
        elif set(op) == {'ref', 'name', 'sha'}:
            if not (isinstance(op['ref'], str) and REPO_RE.match(op['ref']) and isinstance(op['sha'], str)
                    and SHA_RE.match(op['sha']) and isinstance(op['name'], str)
                    and re.match(r'refs/delegate-cron/[A-Za-z0-9._/-]{1,100}\Z', op['name'])
                    and '..' not in op['name'].split('/')):
                return None
            out.append({'ref': op['ref'], 'name': op['name'], 'sha': op['sha']})
        else:
            return None
    return out


# ---- parameter checks (used by catalog validation too) ---------------------------------------------------------------------

FETCHERS = {
    'git-main-since': {'repo': 'repo', 'branch': 'branch', 'depth': 'int'},
    'github-open-prs': {'repo': 'repo', 'author_active_days': 'int', 'skip_labels': 'labels', 'skip_drafts': 'bool',
                        'max_items_per_day': 'int', 'named_extra': 'extra', 'ours_author': 'login'},
    'github-readiness': {'repo': 'repo'},
    'subm-open-prs': {}, 'subm-release-health': {}, 'subm-release-mgmt': {}, 'subm-fbc-addon': {'trigger': 'choice'},
    'evpn-open-prs': {'repos': 'repolist', 'related_search': 'bool', 'max_items': 'int'},
    'jira-issues': {'projects': 'projects', 'component': 'component', 'window_days': 'int', 'max_issues': 'int', 'comments': 'int'},
}
REQUIRED = {'git-main-since': ('repo',), 'github-open-prs': ('repo',), 'github-readiness': ('repo',), 'subm-open-prs': (),
            'subm-release-health': (), 'subm-release-mgmt': (), 'subm-fbc-addon': (), 'evpn-open-prs': (),
            'jira-issues': ('projects',)}
CHOICES = {'trigger': ('weekly', 'pr-changed')}
INT_RANGE = {'depth': (1, 100000), 'author_active_days': (1, 3650), 'max_items_per_day': (1, 20), 'max_items': (1, 50),
             'window_days': (1, 30), 'max_issues': (1, 40), 'comments': (0, 3)}
JIRA_PROJECT_RE = re.compile(r'[A-Z][A-Z0-9]{1,9}\Z')
JIRA_COMPONENT_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9 ._/-]{0,59}\Z')


def params_error(name, params):
    """Why params are not valid for fetcher name, or None."""
    if name not in FETCHERS:
        return 'unknown fetcher'
    if not isinstance(params, dict):
        return 'prefetch must be a mapping'
    spec = FETCHERS[name]
    for key in params:
        if key != 'fetcher' and key not in spec:
            return 'unknown prefetch key %s' % str(key)[:30]
    for key in REQUIRED[name]:
        if key not in params:
            return 'prefetch needs %s' % key
    for key, value in params.items():
        if key == 'fetcher':
            continue
        kind = spec[key]
        if kind == 'repo' and not (isinstance(value, str) and REPO_RE.match(value)):
            return '%s must be OWNER/NAME' % key
        if kind == 'branch' and not (isinstance(value, str) and BRANCH_RE.match(value) and '..' not in value):
            return '%s is not a branch name' % key
        if kind == 'int':
            lo, hi = INT_RANGE[key]
            if type(value) is not int or not lo <= value <= hi:
                return '%s must be a whole number from %d to %d' % (key, lo, hi)
        if kind == 'bool' and type(value) is not bool:
            return '%s must be true or false' % key
        if kind == 'labels' and not (isinstance(value, list) and len(value) <= 20
                                     and all(isinstance(v, str) and LABEL_RE.match(v) for v in value)):
            return '%s must be a list of up to 20 label names' % key
        if kind == 'extra' and not (isinstance(value, list) and len(value) <= MAX_NAMED_EXTRA
                                    and all(isinstance(v, str) and EXTRA_RE.match(v) for v in value)):
            return '%s must be a list of up to %d OWNER/REPO#N items' % (key, MAX_NAMED_EXTRA)
        if kind == 'login' and not (isinstance(value, str) and LOGIN_RE.match(value)):
            return '%s is not a GitHub login' % key
        if kind == 'repolist' and not (isinstance(value, list) and 1 <= len(value) <= 5
                                       and all(isinstance(v, str) and REPO_RE.match(v) for v in value)):
            return '%s must be a list of 1 to 5 OWNER/NAME items' % key
        if kind == 'projects' and not (isinstance(value, list) and 1 <= len(value) <= 10
                                       and all(isinstance(v, str) and JIRA_PROJECT_RE.match(v) for v in value)):
            return '%s must be a list of 1 to 10 Jira project keys (capitals and digits)' % key
        if kind == 'component' and not (isinstance(value, str) and JIRA_COMPONENT_RE.match(value)):
            return '%s is not a plain component name' % key
        if kind == 'choice' and value not in CHOICES[key]:
            return '%s must be one of %s' % (key, ', '.join(CHOICES[key]))
    return None


# ---- fetchers -----------------------------------------------------------------------------------------------------------

def commit_time(env, repo_path, sha):
    out = git_out(env, ['log', '-1', '--format=%cI', sha], cwd=repo_path).strip()
    return datetime.datetime.fromisoformat(out) if out else None


def fetch_git_main_since(env, params, state_dir, snap_root, task):
    """Prompt 01: main since the last ok run. Item `main`: repo/, last-run.txt, merged.json, ci/main-status.json."""
    repo, branch = params['repo'], params.get('branch', 'main')
    key = 'prefetch/%s/main.json' % task
    last = read_state(state_dir, key).get('head', '')
    last = last if SHA_RE.match(last or '') else ''
    mirror = ensure_mirror(env, state_dir, repo, ['+refs/heads/%s:refs/heads/%s' % (branch, branch)], params.get('depth'))
    head = git_out(env, ['rev-parse', '--verify', 'refs/heads/' + branch], cwd=mirror, bare=True).strip()
    if last and head == last:
        return Result(note='no new commits on %s since the last run' % branch)
    snap = make_dir(os.path.join(snap_root, 'main'))
    make_repo(env, mirror, os.path.join(snap, 'repo'), '%s/%s.git' % (env.git_base, repo), branch)
    repo_dir = os.path.join(snap, 'repo')
    if last and git(env, ['cat-file', '-e', last + '^{commit}'], cwd=repo_dir, check=False) != 0:
        last = ''  # force-pushed away: treated as a first run
    write_file(os.path.join(snap, 'last-run.txt'), last + '\n' if last else '')
    since = commit_time(env, repo_dir, last) if last else utcnow() - datetime.timedelta(days=DEFAULT_SINCE_DAYS)
    wanted = set(git_out(env, ['log', '--format=%H', '%s..%s' % (last, head) if last else head], cwd=repo_dir).split())
    merged = []
    floor = since - datetime.timedelta(days=1)

    def past_window(page):
        last_one = page[-1] if page and isinstance(page[-1], dict) else {}
        return bool(last_one.get('updated_at')) and parse_time(last_one['updated_at']) < floor

    for pull in api_pages(env, '/repos/%s/pulls?state=closed&sort=updated&direction=desc' % repo, stop=past_window):
        if not isinstance(pull, dict):
            continue
        updated = pull.get('updated_at')
        if updated and parse_time(updated) < floor:
            break
        oid = pull.get('merge_commit_sha')
        if pull.get('merged_at') and (oid in wanted if last else parse_time(pull['merged_at']) >= since):
            merged.append({'number': pull.get('number'), 'title': pull.get('title'),
                           'author': {'login': (pull.get('user') or {}).get('login')},
                           'mergeCommit': {'oid': oid}, 'body': (pull.get('body') or '')[:4000],
                           'mergedAt': pull.get('merged_at')})
    write_json(os.path.join(snap, 'merged.json'), merged)
    status, _ = api_get(env, '/repos/%s/commits/%s/status' % (repo, head))
    make_dir(os.path.join(snap, 'ci'))
    write_json(os.path.join(snap, 'ci', 'main-status.json'), status)
    return Result([Item('main', snap, [{'state': key, 'data': {'head': head}}])])


def review_decision(reviews):
    latest = {}
    for review in reviews:
        user = (review.get('user') or {}).get('login')
        if user and review.get('state') in ('APPROVED', 'CHANGES_REQUESTED', 'DISMISSED'):
            latest[user] = review['state']
    states = set(latest.values())
    if 'CHANGES_REQUESTED' in states:
        return 'CHANGES_REQUESTED'
    return 'APPROVED' if 'APPROVED' in states else ''


def pr_comments(env, repo, number):
    """comments.jsonl lines for a PR: inline, issue and (non-empty) review comments, in that order, bodies capped."""
    rows = []
    for item in api_pages(env, '/repos/%s/pulls/%d/comments' % (repo, number)):
        rows.append({'kind': 'inline', 'user': (item.get('user') or {}).get('login'), 'at': item.get('created_at'),
                     'path': item.get('path'), 'line': item.get('line') or item.get('original_line'),
                     'commit': item.get('commit_id'), 'body': (item.get('body') or '')[:4000]})
    for item in api_pages(env, '/repos/%s/issues/%d/comments' % (repo, number)):
        rows.append({'kind': 'issue', 'user': (item.get('user') or {}).get('login'), 'at': item.get('created_at'),
                     'body': (item.get('body') or '')[:4000]})
    reviews = api_pages(env, '/repos/%s/pulls/%d/reviews' % (repo, number))
    for item in reviews:
        if item.get('body'):
            rows.append({'kind': 'review', 'user': (item.get('user') or {}).get('login'), 'at': item.get('submitted_at'),
                         'state': item.get('state'), 'body': item['body'][:4000]})
    return rows, reviews


def jsonl(rows):
    return ''.join(json.dumps(r, sort_keys=True) + '\n' for r in rows)


def ours_lines(rows, author, since):
    out = []
    for row in rows:
        if row.get('user') != author or (since and (row.get('at') or '') <= since):
            continue
        body = row.get('body') or ''
        if ONE_WORD_RE.match(body):
            continue
        where = '%s:%s' % (row.get('path') or '', row.get('line') or '') if row.get('kind') == 'inline' else ':'
        out.append('%s %s %s' % (row.get('at'), where, ' '.join(body.split())))
    return out


def checks_for(env, repo, sha):
    runs, _ = api_get(env, '/repos/%s/commits/%s/check-runs?per_page=100' % (repo, sha))
    status, _ = api_get(env, '/repos/%s/commits/%s/status' % (repo, sha))
    out = [{'name': r.get('name'), 'status': (r.get('status') or '').upper(), 'conclusion': (r.get('conclusion') or '').upper()}
           for r in (runs.get('check_runs') or [])] if isinstance(runs, dict) else []
    out += [{'context': s.get('context'), 'state': (s.get('state') or '').upper()}
            for s in (status.get('statuses') or [])] if isinstance(status, dict) else []
    return out


def merge_state(pull):
    return {True: 'MERGEABLE', False: 'CONFLICTING'}.get(pull.get('mergeable'), 'UNKNOWN')


def fetch_github_open_prs(env, params, state_dir, snap_root, task):
    """Prompt 02: one item per open PR whose head or comment count changed since its last ok review."""
    repo = params['repo']
    skip_labels = set(params.get('skip_labels', []))
    cutoff = utcnow() - datetime.timedelta(days=params.get('author_active_days', 60))
    pulls = api_pages(env, '/repos/%s/pulls?state=open&sort=updated&direction=asc' % repo)
    candidates = []
    for pull in pulls:
        number = pull.get('number')
        if type(number) is not int:
            continue
        if params.get('skip_drafts', True) and pull.get('draft'):
            continue
        if skip_labels & set(l.get('name') for l in pull.get('labels') or []):
            continue
        if parse_time(pull['updated_at']) < cutoff:
            continue
        # the list call has no comment counts: the PR itself does (comments, review_comments)
        full, _ = api_get(env, '/repos/%s/pulls/%d' % (repo, number))
        count = (full.get('comments') or 0) + (full.get('review_comments') or 0)
        head = (full.get('head') or {}).get('sha') or ''
        old = read_state(state_dir, 'prefetch/%s/pr-%d.json' % (task, number))
        if old.get('head') == head and old.get('count') == count:
            continue
        candidates.append((full, head, count, old))
    limit = min(params.get('max_items_per_day', 3), params.get('_limit', 1000))
    candidates.sort(key=lambda c: c[0]['updated_at'])
    if not candidates:
        return Result(note='no open PR changed since its last review')
    mirror = ensure_mirror(env, state_dir, repo, ['+refs/heads/main:refs/heads/main'] + [
        '+refs/pull/%d/head:refs/pull/%d/head' % (c[0]['number'], c[0]['number']) for c in candidates[:limit]])
    items = []
    for full, head, count, old in candidates[:limit]:
        number = full['number']
        snap = make_dir(os.path.join(snap_root, 'pr%d' % number))
        base_branch = (full.get('base') or {}).get('ref') or 'main'
        git(env, ['fetch', '-q', '--no-tags', '--force', env.git_base + '/%s.git' % repo,
                  '+refs/heads/%s:refs/heads/%s' % (base_branch, base_branch)], cwd=mirror, bare=True)
        make_repo(env, mirror, os.path.join(snap, 'repo'), '%s/%s.git' % (env.git_base, repo), base_branch)
        repo_dir = os.path.join(snap, 'repo')
        git(env, ['fetch', '-q', '--no-tags', mirror, '+refs/pull/%d/head:refs/heads/pr/%d' % (number, number)], cwd=repo_dir,
                local=True)
        prev = old.get('reviewed_head') or ''
        if not (SHA_RE.match(prev) and git(env, ['cat-file', '-e', prev + '^{commit}'], cwd=repo_dir, check=False) == 0):
            ref = git(env, ['cat-file', '-e', 'refs/delegate-cron/%s/%d^{commit}' % (task, number)], cwd=mirror, check=False, bare=True)
            if SHA_RE.match(prev) and ref == 0:
                git(env, ['fetch', '-q', '--no-tags', mirror, '+refs/delegate-cron/%s/%d:refs/heads/prev/%d' % (task, number, number)],
                    cwd=repo_dir, check=False, local=True)
            if not (SHA_RE.match(prev) and git(env, ['cat-file', '-e', prev + '^{commit}'], cwd=repo_dir, check=False) == 0):
                prev = ''
        write_file(os.path.join(snap, 'prev-head.txt'), prev + '\n' if prev else '')
        diff_full = git_out(env, ['diff', 'origin/%s...pr/%d' % (base_branch, number)], cwd=repo_dir).encode('utf-8')
        diff_delta = git_out(env, ['diff', prev, 'pr/%d' % number], cwd=repo_dir).encode('utf-8') if prev else diff_full
        cut_a, ta = cap_bytes(diff_full, MAX_DIFF, 'diff-full.patch')
        cut_b, tb = cap_bytes(diff_delta, MAX_DIFF, 'diff-delta.patch')
        write_file(os.path.join(snap, 'diff-full.patch'), cut_a)
        write_file(os.path.join(snap, 'diff-delta.patch'), cut_b)
        rows, reviews = pr_comments(env, repo, number)
        text, tc = cap_bytes(jsonl(rows).encode('utf-8'), MAX_COMMENTS, 'comments.jsonl')
        write_file(os.path.join(snap, 'comments.jsonl'), text)
        author = params.get('ours_author')
        since = old.get('reviewed_at') or ''
        ours = ours_lines(rows, author, since) if author else []
        write_file(os.path.join(snap, 'ours.txt'), ''.join(l + '\n' for l in ours))
        write_json(os.path.join(snap, 'pr.json'), {
            'number': number, 'title': full.get('title'), 'author': {'login': (full.get('user') or {}).get('login')},
            'isDraft': bool(full.get('draft')), 'labels': [{'name': l.get('name')} for l in full.get('labels') or []],
            'headRefOid': head, 'baseRefOid': (full.get('base') or {}).get('sha'), 'mergeable': merge_state(full),
            'mergeStateStatus': (full.get('mergeable_state') or 'unknown').upper(), 'updatedAt': full.get('updated_at'),
            'reviewDecision': review_decision(reviews), 'statusCheckRollup': checks_for(env, repo, head)})
        if ta or tb or tc:
            write_file(os.path.join(snap, 'truncated.txt'), 'some files were cut at their size cap; see the markers\n')
        extras = params.get('named_extra') or []
        if extras:
            write_json(os.path.join(snap, 'named-extra.json'), [named_extra(env, e) for e in extras])
        commit = [{'state': 'prefetch/%s/pr-%d.json' % (task, number),
                   'data': {'head': head, 'count': count, 'reviewed_head': head, 'reviewed_at': iso(utcnow())}},
                  {'ref': repo, 'name': 'refs/delegate-cron/%s/%d' % (task, number), 'sha': head}]
        items.append(Item('pr%d' % number, snap, commit, full['updated_at']))
    return Result(items)


def named_extra(env, item):
    """Read-only status of OWNER/REPO#N: title, state, merged, head sha, check states. Nothing else is fetched."""
    repo, number = EXTRA_RE.match(item).groups()
    pull, _ = api_get(env, '/repos/%s/pulls/%s' % (repo, number))
    head = (pull.get('head') or {}).get('sha') or ''
    return {'item': item, 'title': pull.get('title'), 'state': pull.get('state'), 'merged': bool(pull.get('merged')),
            'headRefOid': head, 'checks': checks_for(env, repo, head) if head else []}


def fetch_github_readiness(env, params, state_dir, snap_root, task):
    """Prompt 03: one item `weekly`: prs.json for every open PR, comments/<n>.jsonl, pr/<n> refs, main-status.json."""
    repo = params['repo']
    pulls = api_pages(env, '/repos/%s/pulls?state=open&sort=updated&direction=desc' % repo)
    refs = ['+refs/heads/main:refs/heads/main'] + ['+refs/pull/%d/head:refs/pull/%d/head' % (p['number'], p['number'])
                                                  for p in pulls if not p.get('draft')]
    mirror = ensure_mirror(env, state_dir, repo, refs)
    snap = make_dir(os.path.join(snap_root, 'weekly'))
    make_repo(env, mirror, os.path.join(snap, 'repo'), '%s/%s.git' % (env.git_base, repo), 'main')
    repo_dir = os.path.join(snap, 'repo')
    make_dir(os.path.join(snap, 'comments'))
    listing = []
    for pull in pulls:
        number = pull['number']
        full, _ = api_get(env, '/repos/%s/pulls/%d' % (repo, number))
        rows, reviews = pr_comments(env, repo, number)
        text, _cut = cap_bytes(jsonl(rows).encode('utf-8'), MAX_COMMENTS, 'comments')
        write_file(os.path.join(snap, 'comments', '%d.jsonl' % number), text)
        head = (pull.get('head') or {}).get('sha')
        if not pull.get('draft'):
            git(env, ['fetch', '-q', '--no-tags', mirror, '+refs/pull/%d/head:refs/heads/pr/%d' % (number, number)], cwd=repo_dir,
                local=True)
        listing.append({'number': number, 'title': pull.get('title'), 'author': {'login': (pull.get('user') or {}).get('login')},
                        'isDraft': bool(pull.get('draft')), 'labels': [{'name': l.get('name')} for l in pull.get('labels') or []],
                        'headRefOid': head, 'baseRefName': (pull.get('base') or {}).get('ref'),
                        'mergeable': merge_state(full), 'mergeStateStatus': (full.get('mergeable_state') or 'unknown').upper(),
                        'updatedAt': pull.get('updated_at'), 'reviewDecision': review_decision(reviews),
                        'statusCheckRollup': checks_for(env, repo, head) if head else []})
    write_json(os.path.join(snap, 'prs.json'), listing)
    main_sha = git_out(env, ['rev-parse', 'origin/main'], cwd=repo_dir).strip()
    status, _ = api_get(env, '/repos/%s/commits/%s/status' % (repo, main_sha))
    write_json(os.path.join(snap, 'main-status.json'), status)
    return Result([Item('weekly', snap)])


# ---- Submariner snapshots (the four prompts of ~/tmp/t/cron-prompts/subm/SPEC.md) ----------------------------------------
# One item per task, a time window measured from the fetcher's own start. A failed request is recorded in manifest.json
# errors[] and the snapshot goes on; a rate limit is not recorded: the task waits and fetches again.

SUBM_ORG = 'submariner-io'
SUBM_OPEN_REPOS = ('submariner', 'submariner-operator', 'lighthouse', 'shipyard', 'admiral', 'subctl', 'cloud-prepare',
                   'submariner-charts', 'submariner-bot', 'releases', 'enhancements', 'submariner-diagnostics')
SUBM_HEALTH_REPOS = ('submariner', 'submariner-operator', 'lighthouse', 'shipyard', 'admiral', 'subctl', 'cloud-prepare',
                     'submariner-charts')
SRM_REPO = 'stolostron/submariner-release-management'
FBC_REPO = 'stolostron/submariner-operator-fbc'
ADDON_REPO = 'stolostron/submariner-addon'
RELEASES_REPO = 'submariner-io/releases'
BOT_AUTHORS = frozenset(['dependabot[bot]', 'renovate[bot]', 'submariner-bot'])
RELEASE_BRANCH_RE = re.compile(r'release-0\.([0-9]{1,4})\Z')
BUNDLE_FILE_RE = re.compile(r'catalog-[^/]+/bundles/[^/]+\.yaml\Z')
CODELOAD = 'https://codeload.github.com/'
SKIP_DIRS = frozenset(['vendor', '.git', 'node_modules'])
TEXT_CAP = 4000
REVIEW_CAP = 1500
COMMIT_CAP = 2000
MAX_SUBM_DIFF = 204800
MAX_PR_FILES = 300
MAX_PR_COMMITS = 100
MAX_LISTED_COMMITS = 250  # the most the pull request commits endpoint lists, oldest first
MAX_PR_JSON = 400 * 1024
MAX_TARBALL = 100 * 1024 * 1024
MAX_SNAP = 800 * 1024 * 1024
MAX_TREE_FILE = 2 * 1024 * 1024
MAX_BUNDLE_FILE = 8 * 1024 * 1024
MAX_TREE_FILES = 100000
MAX_UNPACKED = 2 * 1024 * 1024 * 1024
DOWNLOAD_SECONDS = 600
MAX_NOTES = 40
MAX_TREE_ENTRIES = 400000  # entries inspected per tarball, whatever is kept

THREADS_QUERY = ('query($o:String!,$n:String!,$p:Int!){repository(owner:$o,name:$n){pullRequest(number:$p){'
                 'reviewThreads(first:100){totalCount nodes{isResolved isOutdated path line comments(first:20){totalCount nodes{'
                 'author{login} body createdAt}}}}}}}')


def cut(text, limit):
    text = text if isinstance(text, str) else ''
    return text if len(text) <= limit else text[:limit] + '...[cut]'


def fail(message):
    raise FetchError(message)


def get_data(env, path, accept='application/vnd.github+json'):
    return api_get(env, path, accept)[0]


class Snap(object):
    """One snapshot folder, its manifest's errors[] and truncated[] lists and its byte count."""

    def __init__(self, env, root, prompt, window_hours):
        self.env = env
        self.root = root
        self.prompt = prompt
        self.window_hours = window_hours
        self.now = utcnow()
        self.since = self.now - datetime.timedelta(hours=window_hours)
        self.errors = []
        self.truncated = []
        self.notes_dropped = 0
        self.repos = []
        self.bytes = 0

    def step(self, what, func, *args, **kwargs):
        """func(*args), or None after recording the failure. quiet404=True: a missing thing is not an error."""
        quiet404 = kwargs.pop('quiet404', False)
        try:
            return func(*args, **kwargs)
        except RateLimited:
            raise
        except FetchError as exc:
            if not (quiet404 and exc.status == 404):
                if len(self.errors) < 200:
                    self.errors.append({'what': what[:120], 'status': exc.status or 'error', 'msg': str(exc)[:100]})
            return None

    def note(self, what, reason):
        """Record a cut; finish() says how many notes were left out."""
        if len(self.truncated) < MAX_NOTES:
            self.truncated.append({'what': what[:120], 'reason': reason})
        else:
            self.notes_dropped += 1

    def note_cut(self, what, kept, total):
        """Note a list GitHub said is longer than what its one page gave."""
        if type(total) is int and total > kept:
            self.note(what, 'only %d of %d are kept' % (kept, total))

    def put(self, rel, data):
        if isinstance(data, str):
            data = data.encode('utf-8')
        if self.bytes + len(data) > MAX_SNAP:
            self.note(rel, 'over the 800 MB snapshot cap')
            return False
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        write_file(path, data)
        self.bytes += len(data)
        return True

    def put_json(self, rel, obj):
        return self.put(rel, json.dumps(obj, indent=1, sort_keys=True) + '\n')

    def finish(self, extra=None):
        if self.notes_dropped:  # one more than MAX_NOTES: a reader must know the list is not whole
            self.truncated.append({'what': 'notes', 'reason': '%d more notes were left out' % self.notes_dropped})
            self.notes_dropped = 0
        manifest = {'generated_at': iso(self.now), 'prompt': self.prompt, 'window_start': iso(self.since),
                    'window_hours': self.window_hours, 'repos': sorted(set(self.repos)), 'truncated': self.truncated,
                    'errors': self.errors}
        manifest.update(extra or {})
        # the manifest is small (errors and notes are capped) and always written, so a full snapshot still lists what it lacks
        data = (json.dumps(manifest, indent=1, sort_keys=True) + '\n').encode('utf-8')
        os.makedirs(self.root, mode=0o700, exist_ok=True)
        write_file(os.path.join(self.root, 'manifest.json'), data)
        self.bytes += len(data)


# ---- pull requests ---------------------------------------------------------------------------------------------------------

def list_open_prs(env, repo, since=None):
    """Open, non-draft PRs of repo, newest update first; with since, only those updated at or after it."""
    stop = None
    cutoff = iso(since) if since else None
    if cutoff:
        def stop(page):
            return bool(page) and isinstance(page[-1], dict) and (page[-1].get('updated_at') or '') < cutoff
    pulls = api_pages(env, '/repos/%s/pulls?state=open&sort=updated&direction=desc' % repo, stop=stop)
    return [p for p in pulls if isinstance(p, dict) and type(p.get('number')) is int and not p.get('draft')
            and (cutoff is None or (p.get('updated_at') or '') >= cutoff)]


def pr_author(pull):
    return (pull.get('user') or {}).get('login') or ''


def order_prs(pulls, bots_last=True):
    """pulls = [(name, pull)], newest first, human authors before bots."""
    pulls = sorted(pulls, key=lambda c: c[1].get('updated_at') or '', reverse=True)
    if bots_last:
        pulls.sort(key=lambda c: pr_author(c[1]) in BOT_AUTHORS or pr_author(c[1]).endswith('[bot]'))
    return pulls


def review_state(reviews):
    return review_decision(reviews) or 'NONE'


def fetch_threads(snap, repo, number):
    owner, name = repo.split('/')
    what = '%s#%d' % (repo, number)
    reply = api_get(snap.env, '/graphql', 'application/json',
                    body={'query': THREADS_QUERY, 'variables': {'o': owner, 'n': name, 'p': number}})[0]
    try:
        found = reply['data']['repository']['pullRequest']['reviewThreads']
        nodes = found['nodes'] if isinstance(found['nodes'], list) else []
    except (KeyError, TypeError):
        raise FetchError('GraphQL gave no review threads')
    snap.note_cut(what + ' review threads', len(nodes), found.get('totalCount'))
    out, cut_threads = [], 0
    for node in nodes:
        if not isinstance(node, dict):
            continue
        listed = node.get('comments') or {}
        comments = listed.get('nodes') or []
        if type(listed.get('totalCount')) is int and listed['totalCount'] > len(comments):
            cut_threads += 1
        out.append({'resolved': bool(node.get('isResolved')), 'outdated': bool(node.get('isOutdated')),
                    'path': node.get('path'), 'line': node.get('line'),
                    'comments': [{'author': ((c or {}).get('author') or {}).get('login'), 'created_at': (c or {}).get('createdAt'),
                                  'body': cut((c or {}).get('body'), REVIEW_CAP)} for c in comments]})
    if cut_threads:  # one note for the pull request: a note per thread would crowd the others out of MAX_NOTES
        snap.note(what, 'comments of %d of %d review threads are cut' % (cut_threads, len(out)))
    return out


def whole_count(total, kept=0):
    """A count GitHub gave, or None when it is no number a list of `kept` can have: the prompts read None as cut."""
    return total if type(total) is int and total >= kept else None


def write_pr(snap, repo, dirname, pull, light=False):
    """prs/<dirname>/<n>/: meta.json, checks.json and, unless light (or a bot's PR), diff, reviews, threads and commits."""
    env, number = snap.env, pull['number']
    what = '%s#%d' % (repo, number)
    base = 'prs/%s/%d/' % (dirname, number)
    full = snap.step(what, get_data, env, '/repos/%s/pulls/%d' % (repo, number))
    if not isinstance(full, dict):
        return False
    head_sha = (full.get('head') or {}).get('sha') or ''
    if not SHA_RE.match(head_sha):
        snap.step(what, fail, 'no head commit')
        return False
    light = light or pr_author(full) in BOT_AUTHORS
    reviews, diff_cut, files = [], False, None
    if not light:
        got = snap.step(what + ' reviews', api_pages, env, '/repos/%s/pulls/%d/reviews' % (repo, number))
        if got is not None:
            reviews = [{'user': (r.get('user') or {}).get('login'), 'state': r.get('state'), 'commit_id': r.get('commit_id'),
                        'submitted_at': r.get('submitted_at'), 'body': cut(r.get('body'), REVIEW_CAP)}
                       for r in got if isinstance(r, dict)]
            while reviews and len(json.dumps(reviews, indent=1, sort_keys=True)) + 1 > MAX_PR_JSON:
                reviews.pop(0)
                if not any(n['what'] == what + ' reviews' for n in snap.truncated):
                    snap.note(what + ' reviews', 'over the 400 KB file cap: the oldest were left out')
            snap.put_json(base + 'reviews.json', reviews)
            reviews_raw = got
        else:
            reviews_raw = []
        diff = snap.step(what + ' diff', lambda: api_get(env, '/repos/%s/pulls/%d' % (repo, number),
                                                          'application/vnd.github.v3.diff', 'bytes')[0])
        if diff is not None:
            if len(diff) > MAX_SUBM_DIFF:
                piece = diff[:MAX_SUBM_DIFF]
                piece = piece[:piece.rfind(b'\n') + 1] if b'\n' in piece else piece
                diff, diff_cut = piece + b'\n[TRUNCATED at 204800 bytes]\n', True
            snap.put(base + 'diff.patch', diff)
        got = snap.step(what + ' files', api_pages, env, '/repos/%s/pulls/%d/files' % (repo, number), MAX_PR_FILES)
        if got is not None:
            files = [{'filename': f.get('filename'), 'status': f.get('status'), 'additions': f.get('additions'),
                      'deletions': f.get('deletions')} for f in got if isinstance(f, dict)][:MAX_PR_FILES]
        threads = snap.step(what + ' threads', fetch_threads, snap, repo, number)
        comments = snap.step(what + ' comments', api_pages, env, '/repos/%s/issues/%d/comments' % (repo, number), 500)
        if threads is not None or comments is not None:
            issue = [{'author': (c.get('user') or {}).get('login'), 'created_at': c.get('created_at'),
                      'body': cut(c.get('body'), REVIEW_CAP)} for c in comments or [] if isinstance(c, dict)]
            if len(issue) > 50:
                snap.note(what + ' comments', 'only 50 of the first 500 issue comments are kept (the newest of those)')
                issue = issue[-50:]
            threads = threads or []
            # the size is measured the way the file is written; the last threads and the oldest comments go first
            while (threads or issue) and len(json.dumps({'review_threads': threads, 'issue_comments': issue},
                                                         indent=1, sort_keys=True)) + 1 > MAX_PR_JSON:
                if threads:
                    threads.pop()
                else:
                    issue.pop(0)
                if not any(n['what'] == what + ' threads' for n in snap.truncated):
                    snap.note(what + ' threads', 'over the 400 KB file cap: later threads and older comments were left out')
            snap.put_json(base + 'threads.json', {'review_threads': threads, 'issue_comments': issue})
    else:
        reviews_raw = []
    # commits_total: only one above what commits.json holds says something there, so one below it is not checked
    meta = {'number': number, 'title': full.get('title'), 'author': pr_author(full), 'base': (full.get('base') or {}).get('ref'),
            'head_sha': head_sha, 'head_repo': ((full.get('head') or {}).get('repo') or {}).get('full_name'),
            'draft': bool(full.get('draft')), 'state': full.get('state'), 'created_at': full.get('created_at'),
            'updated_at': full.get('updated_at'), 'labels': [l.get('name') for l in full.get('labels') or [] if isinstance(l, dict)],
            'mergeable_state': full.get('mergeable_state'), 'additions': full.get('additions'),
            'deletions': full.get('deletions'), 'changed_files': full.get('changed_files'), 'commits_total': whole_count(full.get('commits')),
            'body': cut(full.get('body'), TEXT_CAP),
            'requested_reviewers': [r.get('login') for r in full.get('requested_reviewers') or [] if isinstance(r, dict)],
            'diff_truncated': diff_cut, 'review_state': review_state(reviews_raw)}
    if files is not None:
        meta['files'] = files
    snap.put_json(base + 'meta.json', meta)
    runs = snap.step(what + ' check runs', get_data, env, '/repos/%s/commits/%s/check-runs?per_page=100' % (repo, head_sha))
    status = snap.step(what + ' statuses', get_data, env, '/repos/%s/commits/%s/status?per_page=100' % (repo, head_sha))
    runs, status = (x if isinstance(x, dict) else None for x in (runs, status))
    # Always written, with the totals beside the lists: a failing check past a cut, or one not fetched, must not read as passing.
    totals = {}
    for part, key in ((runs, 'check_runs'), (status, 'statuses')):
        kept = len((part or {}).get(key) or [])
        total = (part or {}).get('total_count')
        snap.note_cut('%s %s' % (what, key), kept, total)
        totals[key + '_total'] = whole_count(total, kept)  # None: not fetched, or no count to trust
    snap.put_json(base + 'checks.json', {
        **totals,
        'check_runs': [{'name': r.get('name'), 'status': r.get('status'), 'conclusion': r.get('conclusion'),
                        'completed_at': r.get('completed_at')}
                       for r in (runs or {}).get('check_runs') or [] if isinstance(r, dict)],
        'statuses': [{'context': s.get('context'), 'state': s.get('state'), 'description': cut(s.get('description'), 300),
                      'updated_at': s.get('updated_at')}
                     for s in (status or {}).get('statuses') or [] if isinstance(s, dict)]})
    if not light:
        got = snap.step(what + ' commits', api_pages, env, '/repos/%s/pulls/%d/commits' % (repo, number))  # oldest first, 250 at most
        if got is not None:
            kept = got[-MAX_PR_COMMITS:]
            total = full.get('commits')
            if type(total) is int and total > MAX_LISTED_COMMITS:  # GitHub lists the oldest 250 only: the newest commits are not here
                snap.note(what + ' commits', 'only %d of %d are kept: the newest of the oldest %d, so the newest %d commits are missing'
                          % (len(kept), total, MAX_LISTED_COMMITS, total - MAX_LISTED_COMMITS))
            else:
                snap.note_cut(what + ' commits', len(kept), total)
            snap.put_json(base + 'commits.json', [
                {'sha': c.get('sha'), 'message': cut(((c.get('commit') or {}).get('message')), COMMIT_CAP),
                 'author': (c.get('author') or {}).get('login'),  # the GitHub login only: the git name below is free text
                 'git_author_name': cut(((c.get('commit') or {}).get('author') or {}).get('name'), 200),
                 'date': (((c.get('commit') or {}).get('committer')) or {}).get('date')} for c in kept if isinstance(c, dict)])
    return True


# ---- checkouts: the tarball of one branch, extracted as plain text files ----------------------------------------------------

def api_location(env, path):
    """Where the API redirects path to (the token is sent to the API host only, never to the download host)."""
    url, request = api_request(env, path, 'application/vnd.github+json')
    try:
        with _OPENER.open(request, timeout=HTTP_TIMEOUT):
            raise FetchError('the tarball call gave no redirect')
    except urllib.error.HTTPError as exc:
        head = dict((k.lower(), v) for k, v in exc.headers.items())
        exc.close()
        if exc.code in (301, 302, 303, 307, 308) and head.get('location'):
            return head['location']
        raise http_error(exc, url, head)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise transport_error(exc)


def download(env, url, out, limit):
    """Stream url into the file out, with no credentials. False when it is over limit bytes."""
    if not (url.startswith(CODELOAD) or (env.allow_file and url.startswith(env.api_base + '/'))):
        raise FetchError('a download from another host was refused')
    request = urllib.request.Request(url, headers={'User-Agent': 'delegate-cron'})
    deadline = time.monotonic() + DOWNLOAD_SECONDS
    total = 0
    try:
        with _OPENER.open(request, timeout=HTTP_TIMEOUT) as response:
            while True:
                chunk = response.read(65536)
                if not chunk:
                    return True
                total += len(chunk)
                if total > limit:
                    return False
                if time.monotonic() > deadline:
                    raise FetchError('the download took over %d seconds' % DOWNLOAD_SECONDS)
                out.write(chunk)
    except urllib.error.HTTPError as exc:
        raise http_error(exc, url, {})
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise transport_error(exc)


def extract_tree(snap, tmp, dest_rel, what):
    """Regular text files of the tarball in tmp under snap/dest_rel, minus the top folder, vendor/, .git/ and node_modules/;
    never a link, device or file over 2 MB (8 MB for catalog bundles) or one with a NUL byte in its first 8 KB."""
    dest = os.path.join(snap.root, dest_rel)
    make_dir(dest)
    seen = count = skipped = entries = 0
    try:
        with tarfile.open(fileobj=tmp, mode='r:gz') as tar:
            for member in tar:
                tar.members = []  # tarfile would keep every member's metadata in memory otherwise
                entries += 1
                seen += max(member.size, 0)
                if seen > MAX_UNPACKED or count >= MAX_TREE_FILES or entries > MAX_TREE_ENTRIES:
                    snap.note(what, 'over the unpacked size or file count cap')
                    break
                if not member.isreg():
                    continue
                parts = member.name.split('/')[1:]
                if (not parts or any(p in ('', '.', '..') or len(p) > 200 or '\0' in p for p in parts)
                        or any(p in SKIP_DIRS for p in parts)):
                    continue
                rel = '/'.join(parts)
                limit = MAX_BUNDLE_FILE if BUNDLE_FILE_RE.match(rel) else MAX_TREE_FILE
                if member.size > limit:
                    skipped += 1
                    continue
                if snap.bytes + member.size > MAX_SNAP:
                    snap.note(what, 'over the 800 MB snapshot cap')
                    break
                source = tar.extractfile(member)
                head = source.read(8192)
                if b'\0' in head:
                    continue
                path = os.path.join(dest, rel)
                try:
                    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                except OSError:
                    continue  # a name that clashes with an earlier one
                with os.fdopen(fd, 'wb') as handle:
                    handle.write(head)
                    while True:
                        chunk = source.read(65536)
                        if not chunk:
                            break
                        handle.write(chunk)
                snap.bytes += member.size
                count += 1
    except (tarfile.TarError, EOFError, zlib.error) as exc:
        raise FetchError('the tarball is not readable (%s)' % type(exc).__name__)
    if skipped:
        snap.note(what, '%d files over the size cap were left out' % skipped)


def fetch_tree(snap, repo, ref, dest_rel):
    """The checkout of repo at ref under dest_rel; False when it could not be made (recorded in the manifest)."""
    what = 'tarball %s@%s' % (repo, ref)
    if not (isinstance(ref, str) and BRANCH_RE.match(ref) and '..' not in ref):
        snap.step(what, fail, 'not a branch name')
        return False

    def run():
        url = api_location(snap.env, '/repos/%s/tarball/%s' % (repo, urllib.parse.quote(ref, safe='/')))
        with tempfile.TemporaryFile(dir=snap.root) as tmp:
            if not download(snap.env, url, tmp, MAX_TARBALL):
                snap.note(what, 'over the 100 MB cap')
                return False
            tmp.seek(0)
            extract_tree(snap, tmp, dest_rel, what)
        return True

    return bool(snap.step(what, run))


def default_branch(snap, repo):
    data = snap.step('repository ' + repo, get_data, snap.env, '/repos/' + repo)
    name = data.get('default_branch') if isinstance(data, dict) else None
    return name if isinstance(name, str) else None


# ---- the fetchers ------------------------------------------------------------------------------------------------------------

def pr_key(repo, pull):
    """OWNER/REPO#N@head@updated: a pull request whose key is unchanged since the last ok run has nothing new to review."""
    return '%s#%d@%s@%s' % (repo, pull['number'], (pull.get('head') or {}).get('sha') or '', pull.get('updated_at') or '')


def seen_rel(task):
    return 'prefetch/%s/seen.json' % task


def all_seen(state_dir, task, keys):
    """True when every key was in the snapshot of the last ok run of this task (the keys are never trusted beyond a compare)."""
    seen = read_state(state_dir, seen_rel(task)).get('keys')
    return bool(keys) and isinstance(seen, list) and set(keys) <= set(k for k in seen if isinstance(k, str))


def seen_commit(state_dir, task, written, listed, folders=None):
    """What to record once the run is ok: the keys of the pull requests this snapshot holds that the run covered, and the earlier ones that are
    still listed. Over-cap pull requests are not recorded, so they still count as changed. The written ones are only candidates
    (`cover`): apply_commit keeps those the run's cursor lists as covered."""
    old = read_state(state_dir, seen_rel(task)).get('keys')
    keep = [k for k in old if isinstance(k, str) and k in set(listed)] if isinstance(old, list) else []
    cover = sorted(set(written))[:60]
    data = {'keys': sorted(set(keep))[:100], 'cover': cover}
    if folders:  # the prs/ folder of each key when it is not the repository's name (a cursor writes FOLDER#N@head)
        data['dir'] = [folders.get(k, '') for k in cover]
    return [{'state': seen_rel(task), 'data': data}]


def fetch_subm_open_prs(env, params, state_dir, snap_root, task):
    """Prompt 01: the open PRs of twelve submariner-io repositories updated in the last 24 hours (25 at most), with the
    base branch of each checked out."""
    item = os.path.join(snap_root, 'daily')
    snap = Snap(env, item, '01', 24)
    found, listed = [], 0
    for name in SUBM_OPEN_REPOS:
        repo = '%s/%s' % (SUBM_ORG, name)
        pulls = snap.step('list ' + repo, list_open_prs, env, repo, snap.since)
        if pulls is not None:
            listed += 1
            snap.repos.append(repo)
            found += [(name, p) for p in pulls]
    if not listed:
        raise FetchError('no repository could be listed')
    if not found:
        if listed < len(SUBM_OPEN_REPOS):
            raise FetchError('some repositories could not be listed, so "no change" is not known')
        return Result(note='no open pull request changed in the last 24 hours')
    listed_keys = [pr_key('%s/%s' % (SUBM_ORG, n), p) for n, p in found]
    if listed == len(SUBM_OPEN_REPOS) and all_seen(state_dir, task, listed_keys):
        return Result(note='no pull request head or update differs from the last reviewed run')
    found = order_prs(found)
    for name, pull in found[25:]:
        snap.note('%s/%s#%d' % (SUBM_ORG, name, pull['number']), 'over the 25-PR cap')
    make_dir(item)
    checkouts = []
    written = []
    for name, pull in found[:25]:
        if write_pr(snap, '%s/%s' % (SUBM_ORG, name), name, pull):
            written.append(pr_key('%s/%s' % (SUBM_ORG, name), pull))
            base = (pull.get('base') or {}).get('ref')
            if (name, base) not in checkouts:
                checkouts.append((name, base))
    for name, base in checkouts[12:]:
        snap.note('checkout %s@%s' % (name, base), 'over the 12-checkout cap')
    for name, base in checkouts[:12]:
        if isinstance(base, str):
            fetch_tree(snap, '%s/%s' % (SUBM_ORG, name), base, 'repos/%s/%s' % (name, base.replace('/', '__')))
    snap.finish()
    return Result([Item('daily', item, seen_commit(state_dir, task, written, listed_keys))])


def release_branches(env):
    """The four newest release-0.N branches of submariner plus devel."""
    names = [b.get('name') for b in api_pages(env, '/repos/%s/submariner/branches' % SUBM_ORG) if isinstance(b, dict)]
    rel = sorted((n for n in names if isinstance(n, str) and RELEASE_BRANCH_RE.match(n)),
                 key=lambda n: int(RELEASE_BRANCH_RE.match(n).group(1)), reverse=True)[:4]
    return names, rel + ['devel']


def fetch_releases(snap, active):
    """The releases repository as text: its default branch under releases/ and, since a z-stream's definition is only on its
    release branch, each active release branch it has under releases-by-branch/<branch>/."""
    branch = default_branch(snap, RELEASES_REPO)
    if branch:
        fetch_tree(snap, RELEASES_REPO, branch, 'releases')
    listed = snap.step('branches ' + RELEASES_REPO, api_pages, snap.env, '/repos/%s/branches' % RELEASES_REPO)
    present = [b.get('name') for b in listed or [] if isinstance(b, dict)]
    for name in active:
        if RELEASE_BRANCH_RE.match(name) and name in present:
            fetch_tree(snap, RELEASES_REPO, name, 'releases-by-branch/' + name)


def branch_health(snap, repo, branch):
    env = snap.env
    quoted = urllib.parse.quote(branch, safe='')
    info = snap.step('%s branch %s' % (repo, branch), get_data, env, '/repos/%s/branches/%s' % (repo, quoted))
    if not isinstance(info, dict):
        return None
    commit = info.get('commit') or {}
    out = {'head_sha': commit.get('sha'), 'head_commit_date': (((commit.get('commit') or {}).get('committer')) or {}).get('date'),
           'ahead_by': 0, 'behind_by': 0, 'workflow_runs': []}
    if branch != 'devel':
        cmp = snap.step('%s compare %s' % (repo, branch), get_data, env, '/repos/%s/compare/devel...%s' % (repo, quoted))
        if isinstance(cmp, dict):
            out['ahead_by'], out['behind_by'] = cmp.get('ahead_by'), cmp.get('behind_by')
    runs = snap.step('%s runs %s' % (repo, branch), get_data, env, '/repos/%s/actions/runs?branch=%s&per_page=100' % (repo, quoted))
    by_path = {}
    for run in (runs or {}).get('workflow_runs') or []:
        if isinstance(run, dict):
            by_path.setdefault(run.get('path') or '', []).append(run)
    for path in sorted(by_path):
        for run in sorted(by_path[path], key=lambda r: r.get('created_at') or '', reverse=True)[:10]:
            out['workflow_runs'].append({'workflow': run.get('name'), 'path': run.get('path'), 'event': run.get('event'),
                                         'status': run.get('status'), 'conclusion': run.get('conclusion'),
                                         'created_at': run.get('created_at'), 'head_sha': run.get('head_sha'),
                                         'run_number': run.get('run_number')})
    gomod = snap.step('%s go.mod %s' % (repo, branch), lambda: api_get(
        env, '/repos/%s/contents/go.mod?ref=%s' % (repo, quoted), 'application/vnd.github.raw', 'bytes')[0], quiet404=True)
    if gomod is not None:
        snap.put('gomod/%s/%s/go.mod' % (repo.split('/')[1], branch.replace('/', '__')), gomod[:MAX_TREE_FILE])
    return out


def merged_recently(snap, repo, branch, days=14):
    cutoff = iso(snap.now - datetime.timedelta(days=days))

    def stop(page):
        return bool(page) and isinstance(page[-1], dict) and (page[-1].get('updated_at') or '') < cutoff

    pulls = snap.step('%s merged %s' % (repo, branch), api_pages, snap.env,
                      '/repos/%s/pulls?state=closed&base=%s&sort=updated&direction=desc' % (repo, urllib.parse.quote(branch, safe='')),
                      None, stop)
    out = []
    for pull in pulls or []:
        if isinstance(pull, dict) and pull.get('merged_at') and pull['merged_at'] >= cutoff:
            out.append({'number': pull.get('number'), 'title': pull.get('title'), 'base': (pull.get('base') or {}).get('ref'),
                        'merged_at': pull['merged_at'], 'merge_commit_sha': pull.get('merge_commit_sha'),
                        'labels': [l.get('name') for l in pull.get('labels') or [] if isinstance(l, dict)],
                        'author': pr_author(pull)})
    return out[:100]


def fetch_subm_release_health(env, params, state_dir, snap_root, task):
    """Prompt 02: the state of the four newest release branches and devel in eight repositories, the PRs merged in 14 days,
    open backport PRs, go.mod files, tags and the releases repository."""
    item = os.path.join(snap_root, 'health')
    snap = Snap(env, item, '02', 336)
    names, active = release_branches(env)
    make_dir(item)
    branches, merged = {}, {}
    for name in SUBM_HEALTH_REPOS:
        repo = '%s/%s' % (SUBM_ORG, name)
        snap.repos.append(repo)
        present = set(names) if name == 'submariner' else None
        if present is None:
            listed = snap.step('branches ' + repo, api_pages, env, '/repos/%s/branches' % repo)
            present = set(b.get('name') for b in listed or [] if isinstance(b, dict))
        last = snap.step('dependent-issues ' + repo, get_data, env,
                         '/repos/%s/actions/workflows/dependent-issues.yml/runs?status=success&per_page=1' % repo, quiet404=True)
        runs = (last or {}).get('workflow_runs') if isinstance(last, dict) else None
        branches[name] = {'dependent_issues_last_success': runs[0].get('created_at') if runs else None, 'branches': {}}
        merged[name] = []
        for branch in active:
            if branch not in present:
                continue
            health = branch_health(snap, repo, branch)
            if health is not None:
                branches[name]['branches'][branch] = health
            merged[name] += merged_recently(snap, repo, branch)
        snap.put_json('merged/%s.json' % name, merged[name][:100])
        opened = snap.step('open PRs ' + repo, api_pages, env, '/repos/%s/pulls?state=open' % repo)
        for pull in opened or []:
            if (isinstance(pull, dict) and type(pull.get('number')) is int and not pull.get('draft')
                    and RELEASE_BRANCH_RE.match(((pull.get('base') or {}).get('ref')) or '')):
                write_pr(snap, repo, name, pull, light=True)
    snap.put_json('branches.json', {'generated_at': iso(snap.now), 'repos': branches})
    tags = {}
    for repo in ['%s/%s' % (SUBM_ORG, n) for n in SUBM_HEALTH_REPOS] + [RELEASES_REPO]:
        got = snap.step('tags ' + repo, api_pages, env, '/repos/%s/tags' % repo)  # all of them: a cut list would look like missing tags
        if got is not None:  # a failed fetch leaves the repository out, so no tag is judged missing
            tags[repo.split('/')[1]] = [{'name': t.get('name'), 'sha': (t.get('commit') or {}).get('sha')}
                                        for t in got if isinstance(t, dict)]
    snap.repos.append(RELEASES_REPO)
    snap.put_json('tags.json', tags)
    fetch_releases(snap, active)
    snap.finish({'active_branches': active})
    return Result([Item('health', item)])


def fetch_subm_release_mgmt(env, params, state_dir, snap_root, task):
    """Prompt 03: the open PRs of submariner-release-management updated in 48 hours (15 at most) and its main branch."""
    item = os.path.join(snap_root, 'srm')
    snap = Snap(env, item, '03', 48)
    pulls = list_open_prs(env, SRM_REPO, snap.since)
    snap.repos.append(SRM_REPO)
    if not pulls:
        return Result(note='no open pull request changed in the last 48 hours')
    pulls = order_prs([('srm', p) for p in pulls], bots_last=False)
    for _name, pull in pulls[15:]:
        snap.note('%s#%d' % (SRM_REPO, pull['number']), 'over the 15-PR cap')
    make_dir(item)
    fetch_tree(snap, SRM_REPO, 'main', 'srm')
    for _name, pull in pulls[:15]:
        write_pr(snap, SRM_REPO, 'srm', pull)
    snap.finish()
    return Result([Item('srm', item)])


def fetch_subm_fbc_addon(env, params, state_dir, snap_root, task):
    """Prompt 04: the operator FBC and addon repositories and the releases repository, with their open PRs of the last 48
    hours (10 each). trigger pr-changed makes a snapshot only when such a PR exists; weekly always does."""
    trigger = params.get('trigger', 'weekly')
    item = os.path.join(snap_root, 'fbc-addon')
    snap = Snap(env, item, '04', 48)
    found, listed = {}, 0
    for alias, repo in (('fbc', FBC_REPO), ('addon', ADDON_REPO)):
        pulls = snap.step('list ' + repo, list_open_prs, env, repo, snap.since)
        if pulls is not None:
            listed += 1
        found[alias] = (repo, order_prs([(alias, p) for p in pulls or []], bots_last=False))
    if not listed:
        raise FetchError('no repository could be listed')
    listed_keys = [pr_key(v[0], p) for v in found.values() for _n, p in v[1]]
    if trigger == 'pr-changed' and not any(v[1] for v in found.values()):
        if listed < len(found):
            raise FetchError('a repository could not be listed, so "no change" is not known')
        return Result(note='no fbc or addon pull request changed in the last 48 hours')
    if trigger == 'pr-changed' and listed == len(found) and all_seen(state_dir, task, listed_keys):
        return Result(note='no fbc or addon pull request head or update differs from the last reviewed run')
    make_dir(item)
    written, folders = [], {}
    snap.repos += [FBC_REPO, ADDON_REPO, RELEASES_REPO]
    for alias, (repo, pulls) in sorted(found.items()):
        for _name, pull in pulls[10:]:
            snap.note('%s#%d' % (repo, pull['number']), 'over the 10-PR cap')
        branch = default_branch(snap, repo)
        if branch:
            fetch_tree(snap, repo, branch, alias)
        for _name, pull in pulls[:10]:
            if write_pr(snap, repo, alias, pull):
                written.append(pr_key(repo, pull))
                folders[written[-1]] = alias
    _names, active = snap.step('release branches', release_branches, env) or ([], [])
    fetch_releases(snap, active)
    snap.finish({'trigger': trigger})
    return Result([Item('fbc-addon', item, seen_commit(state_dir, task, written, listed_keys, folders))])


EVPN_REPO = 'openshift/evpn-gateway-appliance'
EVPN_RELATED_CAP = 5
EVPN_CHECKOUT_CAP = 6
EVPN_DEFAULT_ITEMS = 25


def related_prs(snap, repos):
    """Open PRs in other public repositories that name one of repos in their text (one search call each: 10 a minute
    unauthenticated; a rate limit is the caller's `waiting`, any other failure is recorded). -> [(OWNER/NAME, search item)]."""
    cutoff = iso(snap.since)
    found, seen = [], set()
    snap.related_failed = False
    for repo in repos:
        query = '"%s" is:pr is:open %s updated:>=%s' % (repo, ' '.join('-repo:' + r for r in repos), cutoff)
        reply = snap.step('search related pull requests', get_data, snap.env,
                          '/search/issues?q=%s&sort=updated&order=desc&per_page=30' % urllib.parse.quote(query, safe=''))
        if reply is None:
            snap.related_failed = True  # "nothing new" is not known
        for item in (reply.get('items') if isinstance(reply, dict) else None) or []:
            if not (isinstance(item, dict) and type(item.get('number')) is int and 'pull_request' in item
                    and not item.get('draft') and (item.get('updated_at') or '') >= cutoff):
                continue
            match = re.search(r'/repos/([^/]+/[^/]+)\Z', str(item.get('repository_url') or ''))
            other = match.group(1) if match else ''
            if not REPO_RE.match(other) or other in repos or (other, item['number']) in seen:
                continue
            seen.add((other, item['number']))
            found.append((other, item))
    return found


def fetch_evpn_open_prs(env, params, state_dir, snap_root, task):
    """The open PRs of the EVPN repositories updated in the last 48 hours (people before bots), PRs in other public repositories
    that name them (a search with its own small cap), and a text checkout of each main repository's default and base branches."""
    repos = list(params.get('repos') or [EVPN_REPO])
    cap = params.get('max_items', EVPN_DEFAULT_ITEMS)
    names = [r.split('/')[1] for r in repos]
    dirs = dict((r, r.split('/')[1] if names.count(r.split('/')[1]) == 1 else r.replace('/', '__')) for r in repos)
    item = os.path.join(snap_root, 'daily')
    snap = Snap(env, item, 'evpn', 48)
    found, listed = [], 0
    for repo in repos:
        pulls = snap.step('list ' + repo, list_open_prs, env, repo, snap.since)
        if pulls is not None:
            listed += 1
            snap.repos.append(repo)
            found += [(repo, p) for p in pulls]
    if not listed:
        raise FetchError('no repository could be listed')
    related = related_prs(snap, repos) if params.get('related_search', True) else []
    if not found and not related:
        if listed < len(repos):
            raise FetchError('some repositories could not be listed, so "no change" is not known')
        return Result(note='no open pull request changed in the last 48 hours')
    listed_keys = [pr_key(r, p) for r, p in found + related]
    if listed == len(repos) and not getattr(snap, 'related_failed', False) and all_seen(state_dir, task, listed_keys):
        return Result(note='no pull request head or update differs from the last reviewed run')
    found = order_prs(found)
    for repo, pull in found[cap:]:
        snap.note('%s#%d' % (repo, pull['number']), 'over the %d-PR cap' % cap)
    related = order_prs(related)
    for repo, pull in related[EVPN_RELATED_CAP:]:
        snap.note('%s#%d' % (repo, pull['number']), 'over the %d-related-PR cap' % EVPN_RELATED_CAP)
    make_dir(item)
    wanted = []
    written = []
    for repo, pull in found[:cap]:
        if write_pr(snap, repo, dirs[repo], pull):
            written.append(pr_key(repo, pull))
            for ref in ((None if repo in [w[0] for w in wanted] else default_branch(snap, repo)),
                        (pull.get('base') or {}).get('ref')):
                if isinstance(ref, str) and (repo, ref) not in wanted:
                    wanted.append((repo, ref))
    for repo, pull in related[:EVPN_RELATED_CAP]:
        if write_pr(snap, repo, repo.replace('/', '__'), pull):
            snap.repos.append(repo)
            written.append(pr_key(repo, pull))
    for repo, ref in wanted[EVPN_CHECKOUT_CAP:]:
        snap.note('checkout %s@%s' % (repo, ref), 'over the %d-checkout cap' % EVPN_CHECKOUT_CAP)
    for repo, ref in wanted[:EVPN_CHECKOUT_CAP]:
        fetch_tree(snap, repo, ref, 'repos/%s/%s' % (dirs[repo], ref.replace('/', '__')))
    snap.finish()
    return Result([Item('daily', item, seen_commit(state_dir, task, written, listed_keys))])


# ---- Jira (read only, through the Jira command line, on the machine it is signed in on) ---------------------------------------

ACLI_TIMEOUT = 60
JIRA_KEY_RE = re.compile(r'[A-Z][A-Z0-9_]{1,19}-[1-9][0-9]{0,8}\Z')
JIRA_BASE_FIELDS = 'summary,description,issuelinks,status,assignee,reporter,priority,issuetype,labels,components,fixVersions,updated,resolution,security'
JIRA_VIEW_FIELDS = JIRA_BASE_FIELDS + ',comment'
JIRA_UNAVAILABLE = 'the Jira command line is missing, not signed in or not answering'
JIRA_SEARCH_FAILING = 'the Jira search keeps failing (not a rate limit): look at the Jira command line sign-in'
JIRA_SEARCH_FAIL_LIMIT = 4  # consecutive ticks whose search exited non-zero before the task is failed, not waiting


def acli_env():
    """The whole environment of the Jira command line. On Linux only, the session bus and runtime folder of this tick's own
    environment (the secret store of the session answers over them); nothing else is passed on."""
    env = {'HOME': os.path.expanduser('~'), 'PATH': '/usr/bin:/bin', 'LANG': 'C', 'LC_ALL': 'C'}
    if sys.platform.startswith('linux'):
        for name in ('DBUS_SESSION_BUS_ADDRESS', 'XDG_RUNTIME_DIR'):
            if os.environ.get(name):
                env[name] = os.environ[name]
    return env


def run_acli(env, args):
    """The Jira command line with a fixed argument list: no shell, a minimal environment, a timeout bounded by the tick, its
    error output thrown away, its output read up to a cap. -> the parsed JSON of its output. Missing, failing or slow is
    RateLimited (`waiting`: no snapshot, nothing quoted); output over the cap or not JSON is a FetchError."""
    path = env.acli or os.path.join(os.path.expanduser('~'), '.local', 'bin', 'acli')
    timeout = ACLI_TIMEOUT
    if env.deadline is not None:
        timeout = min(timeout, env.deadline - time.monotonic())
    if timeout <= 0:
        raise RateLimited(JIRA_UNAVAILABLE)
    out = b''
    late = False
    end = time.monotonic() + timeout
    try:
        # its own process group: on a timeout or an over-long output everything it started dies with it
        with subprocess.Popen([path] + list(args), env=acli_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, start_new_session=True) as proc:
            def stop():
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, 9)
                    except OSError:
                        pass
            try:
                # the read is bounded by the time left, not only the wait: a helper of another session may keep the pipe open
                fd = proc.stdout.fileno()
                while len(out) <= MAX_JSON:
                    left = end - time.monotonic()
                    if left <= 0:
                        late = True
                        break
                    if not select.select([fd], [], [], left)[0]:
                        continue
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    out += chunk
                if late or len(out) > MAX_JSON:
                    stop()
                try:
                    proc.wait(timeout=max(end - time.monotonic(), 0.1))
                except subprocess.TimeoutExpired:
                    late = True
                    stop()
            except BaseException:
                stop()
                raise
    except (OSError, subprocess.SubprocessError):
        raise RateLimited(JIRA_UNAVAILABLE)
    if late:
        raise RateLimited(JIRA_UNAVAILABLE)
    if len(out) > MAX_JSON:
        raise FetchError('the Jira output is over the size cap')
    if proc.returncode != 0:
        err = RateLimited(JIRA_UNAVAILABLE)
        err.status = 'exit'
        raise err
    try:
        return json.loads(out.decode('utf-8'))
    except (ValueError, RecursionError):
        raise FetchError('the Jira output is not JSON')


def adf_text(node, depth=0):
    """Plain text of a Jira rich-text document (or a string), at most 20000 characters."""
    out = []

    def walk(item, level):
        if sum(len(p) for p in out) > 20000 or level > 20:
            return
        if isinstance(item, str):
            out.append(item)
        elif isinstance(item, dict):
            if isinstance(item.get('text'), str):
                out.append(item['text'])
            for child in item.get('content') or []:
                walk(child, level + 1)
            if item.get('type') in ('paragraph', 'heading', 'listItem', 'codeBlock'):
                out.append('\n')
        elif isinstance(item, list):
            for child in item:
                walk(child, level + 1)

    walk(node, depth)
    return ''.join(out).strip()


def jira_name(value):
    if isinstance(value, dict):
        value = value.get('displayName') or value.get('name')
    return cut(value, 100) if isinstance(value, str) else None


def jira_names(values):
    return [n for n in (jira_name(v) for v in (values if isinstance(values, list) else [])[:20]) if n]


def jira_updated(text):
    """The UTC time of a Jira timestamp, or None."""
    match = re.match(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]\d\d:?\d\d)?', text if isinstance(text, str) else '')
    if not match:
        return None
    when = datetime.datetime.strptime(match.group(1), '%Y-%m-%dT%H:%M:%S').replace(tzinfo=datetime.timezone.utc)
    zone = match.group(2)
    if zone and zone != 'Z':
        minutes = int(zone[1:3]) * 60 + int(zone[-2:])
        when -= datetime.timedelta(minutes=minutes if zone[0] == '+' else -minutes)
    return when


def jira_meta(key, fields):
    labels = fields.get('labels')
    all_labels = [l for l in labels if isinstance(l, str)] if isinstance(labels, list) else None
    # an unreadable label list cannot show the issue is clear: treated as restricted
    security = all_labels is None or fields.get('security') is not None or any(l.lower().startswith('security') for l in all_labels) or (
        fields.get('resolution') is None and any(l.startswith('CVE-') for l in all_labels))
    return {'key': key, 'summary': cut(fields.get('summary'), 300), 'type': jira_name(fields.get('issuetype')),
            'priority': jira_name(fields.get('priority')), 'status': jira_name(fields.get('status')),
            'assignee': jira_name(fields.get('assignee')), 'reporter': jira_name(fields.get('reporter')),
            'labels': [cut(l, 100) for l in (all_labels or [])[:20]], 'components': jira_names(fields.get('components')),
            'fixVersions': jira_names(fields.get('fixVersions')), 'updated': cut(fields.get('updated'), 40),
            'security': security, 'description': cut(adf_text(fields.get('description')), REVIEW_CAP),
            'links': jira_links(fields.get('issuelinks'))}


def jira_links(links):
    out = []
    for link in links if isinstance(links, list) else []:
        if not isinstance(link, dict):
            continue
        kind = link.get('type') if isinstance(link.get('type'), dict) else {}
        for side, word in (('outwardIssue', 'outward'), ('inwardIssue', 'inward')):
            other = link.get(side)
            if isinstance(other, dict) and isinstance(other.get('key'), str):
                out.append({'type': cut(kind.get(word) or kind.get('name'), 60), 'key': cut(other['key'], 40)})
    return out[:20]


def jira_comments(fields, count):
    block = fields.get('comment')
    items = [c for c in (block.get('comments') if isinstance(block, dict) else None) or []
             if isinstance(c, dict) and not c.get('visibility') and c.get('jsdPublic') is not False]  # restricted comments are left out
    items.sort(key=lambda c: str(c.get('created') or ''))
    return [{'author': jira_name(c.get('author')), 'created': cut(c.get('created'), 40),
             'body': cut(adf_text(c.get('body')), REVIEW_CAP)} for c in items[-count:]] if count else []


def jira_search(env, state_dir, task, args):
    """The search. A search that exits non-zero keeps the task `waiting`, until it has done so on JIRA_SEARCH_FAIL_LIMIT ticks
    in a row: then it is a failure with a fixed text. The count is kept in the state folder (private file)."""
    rel = 'prefetch/jira-search-fails-%s-%s.json' % (re.sub(r'[^A-Za-z0-9._-]', '_', str(task))[:60],
                                                     hashlib.sha256(str(task).encode('utf-8')).hexdigest()[:8])
    path = state_file(state_dir, rel)
    try:
        found = run_acli(env, args)
    except RateLimited as exc:
        if getattr(exc, 'status', None) != 'exit':
            raise
        count = read_state(state_dir, rel).get('fails')
        count = (count if isinstance(count, int) and 0 <= count < 1000 else 0) + 1
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix='.jira-fails-', suffix='.tmp', dir=os.path.dirname(path))  # 0600, a new name
        with os.fdopen(fd, 'w') as handle:
            handle.write(json.dumps({'fails': count}))
        os.replace(tmp, path)
        if count >= JIRA_SEARCH_FAIL_LIMIT:
            raise FetchError(JIRA_SEARCH_FAILING)
        raise RateLimited(JIRA_UNAVAILABLE)
    try:
        os.unlink(path)
    except OSError:
        pass
    return found


def fetch_jira_issues(env, params, state_dir, snap_root, task):
    """Issues of the named projects updated in the last window_days, read through the Jira command line: meta.json for each
    and, when asked, its last comments. The JQL is built here from the validated catalog values."""
    projects, days = params['projects'], params.get('window_days', 7)
    limit, count = params.get('max_issues', 40), params.get('comments', 0)
    if sys.platform == 'darwin':
        raise FetchError('jira-issues is not run on macOS')
    jql = 'project in (%s)' % ', '.join(projects)
    if params.get('component'):
        jql += ' AND component = "%s"' % params['component']
    jql += ' AND updated >= -%dd ORDER BY updated DESC' % days
    item = os.path.join(snap_root, 'daily')
    snap = Snap(env, item, 'jira', days * 24)
    found = jira_search(env, state_dir, task, ['jira', 'workitem', 'search', '--jql', jql, '--json', '--limit', str(limit)])
    found = found.get('issues') if isinstance(found, dict) else found
    keys = []
    for entry in found if isinstance(found, list) else []:
        key = entry.get('key') if isinstance(entry, dict) else None
        if isinstance(key, str) and JIRA_KEY_RE.match(key) and key.split('-')[0] in projects and key not in keys:
            keys.append(key)
    capped = (len(found) if isinstance(found, list) else 0) >= limit  # the search stopped at max_issues: older issues may be missing
    keys = keys[:limit]
    if not keys:
        return Result(note='no Jira issue changed in the last %d days' % days)
    make_dir(item)
    issues = make_dir(os.path.join(item, 'issues'))
    tried = viewed = kept = 0
    if capped:
        snap.note('search', 'the search stopped at max_issues (%d): older changed issues are not in the snapshot' % limit)
    for key in keys:
        tried += 1
        view = snap.step('view ' + key, view_issue, env, key, JIRA_VIEW_FIELDS if count else JIRA_BASE_FIELDS)
        if view is None:
            continue
        viewed += 1
        fields = view.get('fields') if isinstance(view.get('fields'), dict) else {}
        when = jira_updated(fields.get('updated'))
        if when is not None and when < snap.since:
            continue
        make_dir(os.path.join(issues, key))
        snap.put_json('issues/%s/meta.json' % key, jira_meta(key, fields))
        if count:
            snap.put_json('issues/%s/comments.json' % key, jira_comments(fields, count))
        kept += 1
    if tried and not viewed:
        raise RateLimited(JIRA_UNAVAILABLE)
    if not kept:
        shutil.rmtree(item, ignore_errors=True)
        return Result(note='no Jira issue changed in the last %d days' % days)
    snap.finish()
    return Result([Item('daily', item)])


def view_issue(env, key, fields):
    """One issue's fields. A command that exits non-zero for this issue alone is an error of this step, not of the run."""
    try:
        view = run_acli(env, ['jira', 'workitem', 'view', key, '--fields', fields, '--json'])
    except RateLimited as exc:
        if getattr(exc, 'status', None) == 'exit':
            raise FetchError('the Jira command could not view the issue')
        raise
    if not isinstance(view, dict):
        raise FetchError('the Jira output has an unexpected shape')
    return view


FETCH_FUNCTIONS = {'git-main-since': fetch_git_main_since, 'github-open-prs': fetch_github_open_prs,
                   'evpn-open-prs': fetch_evpn_open_prs, 'jira-issues': fetch_jira_issues,
                   'github-readiness': fetch_github_readiness, 'subm-open-prs': fetch_subm_open_prs,
                   'subm-release-health': fetch_subm_release_health, 'subm-release-mgmt': fetch_subm_release_mgmt,
                   'subm-fbc-addon': fetch_subm_fbc_addon}


def run_fetcher(env, name, params, state_dir, snap_root, task, limit=None):
    """-> Result. Raises RateLimited (waiting) or FetchError (fetch-failed). On failure the snapshot folder is removed.
    limit: how many items may still be started today (None: no limit beyond the fetcher's own)."""
    err = params_error(name, dict(params, fetcher=name))
    if err:
        raise FetchError(err)
    if limit is not None:
        if limit <= 0:
            return Result(note='the daily item cap is reached')
        params = dict(params, _limit=limit)
    make_dir(snap_root)
    try:
        return FETCH_FUNCTIONS[name](env, params, state_dir, snap_root, task)
    except BaseException:
        shutil.rmtree(snap_root, ignore_errors=True)
        raise
