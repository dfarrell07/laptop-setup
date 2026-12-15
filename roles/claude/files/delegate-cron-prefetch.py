"""Prefetch fetchers for delegate-cron (docs/delegate-cron.md § Prefetch): a read-only snapshot folder of PUBLIC GitHub data, built before a run.

A fetcher is a function fetch_<name>(env, params, state_dir, snap_root, task) -> Result. It never runs anything from the
fetched data, never puts the token in a child's argv or environment, and writes only below snap_root (0700/0600) and, for
the mirror, below state_dir/mirrors. Standard library only; Python 3.9 compatible.
"""
import datetime
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request

REPO_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z')
BRANCH_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._/-]{0,99}\Z')
LABEL_RE = re.compile(r'[^\x00-\x1f\x7f]{1,50}\Z')
EXTRA_RE = re.compile(r'([A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9][A-Za-z0-9._-]{0,99})#([1-9][0-9]{0,8})\Z')
LOGIN_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}(\[bot\])?\Z')
SHA_RE = re.compile(r'[0-9a-f]{40}\Z')
ONE_WORD_RE = re.compile(r'\s*/(lgtm|verified|retest|approve|test|hold|cancel|ok-to-test)\b[^\n]*\Z', re.I)

HTTP_TIMEOUT = 30
GIT_TIMEOUT = 600
MAX_PAGES = 30
MAX_JSON = 20 * 1024 * 1024
MAX_DIFF = 2 * 1024 * 1024
MAX_COMMENTS = 5 * 1024 * 1024
MAX_REPO_BYTES = 500 * 1024 * 1024
DEFAULT_SINCE_DAYS = 7
MAX_NAMED_EXTRA = 10


class FetchError(Exception):
    """A fetch that failed for a reason worth a `fetch-failed` outcome. Never carries response bodies."""


class RateLimited(FetchError):
    """GitHub says wait: the task is `waiting`, not failed."""


class Env(object):
    """Where the data comes from. Production: api.github.com and https://github.com. Tests may point both at localhost
    and a local folder (the caller decides, and only under the test marker)."""

    def __init__(self, api_base='https://api.github.com', git_base='https://github.com', token=None, allow_file=False,
                 scratch_home=None):
        self.api_base = api_base.rstrip('/')
        self.git_base = git_base.rstrip('/')
        self.token = token
        self.allow_file = allow_file
        self.scratch_home = scratch_home  # an empty private folder used as HOME for git
        self.requests = 0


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


def api_get(env, path, accept='application/vnd.github+json', want='json'):
    """GET api_base+path. -> (parsed JSON or bytes, headers). The token goes only to api_base."""
    url = path if path.startswith(env.api_base + '/') else env.api_base + path
    if not url.startswith(env.api_base + '/'):
        raise FetchError('refusing a request outside the API host')
    headers = {'Accept': accept, 'X-GitHub-Api-Version': '2022-11-28', 'User-Agent': 'delegate-cron'}
    if env.token:
        headers['Authorization'] = 'Bearer ' + env.token
    request = urllib.request.Request(url, headers=headers)
    env.requests += 1
    try:
        with _OPENER.open(request, timeout=HTTP_TIMEOUT) as response:
            body = response.read(MAX_JSON + 1)
            head = dict((k.lower(), v) for k, v in response.headers.items())
    except urllib.error.HTTPError as exc:
        head = dict((k.lower(), v) for k, v in exc.headers.items())
        if exc.code == 429 or (exc.code == 403 and (head.get('x-ratelimit-remaining') == '0' or 'retry-after' in head)):
            raise RateLimited('rate limited')
        raise FetchError('HTTP %d for %s' % (exc.code, urllib.parse.urlsplit(url).path[:80]))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise FetchError('request failed (%s)' % type(exc).__name__)
    if len(body) > MAX_JSON:
        raise FetchError('response over %d bytes' % MAX_JSON)
    if want == 'bytes':
        return body, head
    try:
        return json.loads(body.decode('utf-8')), head
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise FetchError('malformed JSON from %s' % urllib.parse.urlsplit(url).path[:80])


def api_pages(env, path, limit=None):
    """All items of a paginated list endpoint, following Link rel=next on the API host only."""
    out = []
    url = path + ('&' if '?' in path else '?') + 'per_page=100'
    for _page in range(MAX_PAGES):
        data, head = api_get(env, url)
        if not isinstance(data, list):
            raise FetchError('expected a list from %s' % path[:80])
        out.extend(data)
        if limit and len(out) >= limit:
            return out[:limit]
        match = re.search(r'<([^>]+)>;\s*rel="next"', head.get('link', ''))
        if not match:
            return out
        url = match.group(1)
        if not url.startswith(env.api_base + '/'):
            raise FetchError('a next page on another host was refused')
    raise FetchError('more than %d pages' % MAX_PAGES)


# ---- git ----------------------------------------------------------------------------------------------------------------

def git(env, args, cwd=None, timeout=GIT_TIMEOUT, check=True, want_out=False):
    """git with no user or system config, no hooks, no prompts, no submodules; only https (and file in tests)."""
    allowed = 'always' if env.allow_file else 'never'
    argv = ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'protocol.allow=never', '-c', 'protocol.https.allow=always',
            '-c', 'protocol.file.allow=' + allowed, '-c', 'submodule.recurse=false', '-c', 'core.fsmonitor=false', '-c', 'gc.auto=0', '-c', 'maintenance.auto=false',
            '-c', 'uploadpack.packObjectsHook=', '-c', 'advice.detachedHead=false'] + list(args)
    environment = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': env.scratch_home or tempfile.gettempdir(),
                   'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_TERMINAL_PROMPT': '0',
                   'GIT_ASKPASS': '/bin/false', 'SSH_ASKPASS': '/bin/false', 'LANG': 'C', 'LC_ALL': 'C',
                   'GIT_ATTR_NOSYSTEM': '1'}
    try:
        run = subprocess.run(argv, cwd=cwd, env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise FetchError('git %s failed (%s)' % (args[0], type(exc).__name__))
    if check and run.returncode != 0:
        raise FetchError('git %s exited %d' % (args[0], run.returncode))
    if want_out:
        return run.returncode, run.stdout
    return run.returncode


def git_out(env, args, cwd=None):
    code, out = git(env, args, cwd=cwd, want_out=True)
    return out.decode('utf-8', 'replace')


def mirror_path(state_dir, repo):
    return os.path.join(state_dir, 'mirrors', repo.replace('/', '__') + '.git')


def ensure_mirror(env, state_dir, repo, refspecs, depth=None):
    """A cached bare mirror of repo, fetched for refspecs (a list). -> its path."""
    path = mirror_path(state_dir, repo)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    if not os.path.isdir(os.path.join(path, 'objects')):
        git(env, ['init', '--bare', '-q', path])
    url = '%s/%s.git' % (env.git_base, repo)
    argv = ['fetch', '-q', '--no-tags', '--no-recurse-submodules', '--force', url] + list(refspecs)
    if depth:
        argv.insert(1, '--depth=%d' % depth)
    git(env, argv, cwd=path)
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
    git(env, ['clone', '-q', '--no-hardlinks', '--no-checkout', '--no-tags', mirror, dest])
    git(env, ['remote', 'set-url', 'origin', remote_url], cwd=dest)
    git(env, ['checkout', '-q', '-B', checkout, 'origin/' + checkout], cwd=dest)
    if dir_size(dest) > MAX_REPO_BYTES:
        shutil.rmtree(dest, ignore_errors=True)
        raise FetchError('the clone is over %d MB' % (MAX_REPO_BYTES // 1048576))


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


def apply_commit(env, state_dir, ops):
    """Record what a finished ok run reviewed. ops: {'state': rel, 'data': {...}} and {'ref': repo, 'name': ref, 'sha': sha}."""
    for op in ops:
        if 'state' in op:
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
            git(env, ['update-ref', op['name'], op['sha']], cwd=mirror_path(state_dir, op['ref']), check=False)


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
}
REQUIRED = {'git-main-since': ('repo',), 'github-open-prs': ('repo',), 'github-readiness': ('repo',)}
INT_RANGE = {'depth': (1, 100000), 'author_active_days': (1, 3650), 'max_items_per_day': (1, 20)}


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
    head = git_out(env, ['rev-parse', '--verify', 'refs/heads/' + branch], cwd=mirror).strip()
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
    for pull in api_pages(env, '/repos/%s/pulls?state=closed&sort=updated&direction=desc' % repo):
        if not isinstance(pull, dict):
            continue
        updated = pull.get('updated_at')
        if updated and parse_time(updated) < since - datetime.timedelta(days=1):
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
                  '+refs/heads/%s:refs/heads/%s' % (base_branch, base_branch)], cwd=mirror)
        make_repo(env, mirror, os.path.join(snap, 'repo'), '%s/%s.git' % (env.git_base, repo), base_branch)
        repo_dir = os.path.join(snap, 'repo')
        git(env, ['fetch', '-q', '--no-tags', mirror, '+refs/pull/%d/head:refs/heads/pr/%d' % (number, number)], cwd=repo_dir)
        prev = old.get('reviewed_head') or ''
        if not (SHA_RE.match(prev) and git(env, ['cat-file', '-e', prev + '^{commit}'], cwd=repo_dir, check=False) == 0):
            ref = git(env, ['cat-file', '-e', 'refs/delegate-cron/%s/%d^{commit}' % (task, number)], cwd=mirror, check=False)
            if SHA_RE.match(prev) and ref == 0:
                git(env, ['fetch', '-q', '--no-tags', mirror, '+refs/delegate-cron/%s/%d:refs/heads/prev/%d' % (task, number, number)],
                    cwd=repo_dir, check=False)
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
            git(env, ['fetch', '-q', '--no-tags', mirror, '+refs/pull/%d/head:refs/heads/pr/%d' % (number, number)], cwd=repo_dir)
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


FETCH_FUNCTIONS = {'git-main-since': fetch_git_main_since, 'github-open-prs': fetch_github_open_prs,
                   'github-readiness': fetch_github_readiness}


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
