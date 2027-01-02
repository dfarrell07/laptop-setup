#!/usr/bin/env python3
"""Report machine state, read a saved summary, or record the outcome of a make target.

Published stamp interface under ${XDG_STATE_HOME:-~/.local/state}/laptop-setup/applied/<chunk>.json:
{"schema":1, "chunk":str, "last_success":STAMP|null, "last_attempt":STAMP,
 "last_root_success":STAMP|null, "last_key_success":STAMP|null}. The last two are the last whole-chunk success that did not
skip the become (root) or secret (key) tasks; NOSUDO and NOKEY applies leave them alone. owner-todo reads them.
STAMP = {"time":UTC YYYY-MM-DDTHH:MM:SSZ, "sha":str, "dirty_tree":bool, "host":str,
         "os":str, "config_sha256":str|null, "ansible_core":str|null, "target":str,
         "exit_code":int, "nosudo":bool, "nokey":bool, "covered":[str]}.
Started runs update last_attempt. Only exit zero with whole-chunk coverage replaces last_success.
"""
import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
from functools import lru_cache
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile

# -I omits the checkout from sys.path. Load siblings by their exact paths and
# keep read-only commands from leaving untracked __pycache__ files in a worktree.
sys.dont_write_bytecode = True
SCRIPTS = Path(__file__).resolve().parent
SMOKE_TIMEOUT = 600  # a full run took 103s on a loaded host; past the limit nothing is recorded (auto-apply allows 900s)
ROOT = SCRIPTS.parent


def sibling(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rollout = sibling('rollout')
host_probes = sibling('machine_state_host')
ROOT_WARN = re.compile(r'\b(?:requires root|needs root|re-run as root|re-run with sudo|run with sudo for (?:a )?full check)\b', re.I)
NO_EVIDENCE = re.compile(r'\b(?:not applicable|n/a|not installed|skipped)\b', re.I)
STATES = ('APPLIED', 'PENDING', 'DIRTY', 'UNKNOWN', 'OFF', 'N/A')
# Role selectors from site.yml and their inherited chunk tags.
TAG_CHUNKS = {
    'desktop': ('desktop', 'login_shell', 'chrome'),
    'ssh': ('ssh_client', 'ssh_authorized_keys'),
    'git_repos': ('repos',),
    'notes': ('repos',), 'claude': ('agents', 'agents_swarm', 'delegate_cron'), 'codex': ('agents',), 'grok': ('agents',),
}
SHARED_PATHS = ('common/**', 'site.yml', ':(glob)group_vars/all/*.yml', 'ansible.cfg', 'collections-dist/**')


class StateError(Exception):
    pass


def utc_now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def state_dir():
    base = os.environ.get('XDG_STATE_HOME')
    return (Path(base) if base and Path(base).is_absolute() else Path.home() / '.local/state') / 'laptop-setup'


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise StateError(f'expected a state directory at {path}')
    path.chmod(0o700)


@contextmanager
def locked_directory(path):
    private_dir(path)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def atomic_write(path, content):
    # mkstemp creates a private file on the destination filesystem.
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name + '-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(content)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def read_json(path):
    if path.is_symlink():
        raise StateError(f'refusing symbolic link {path.name}')
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None


def read_stamp(path):
    """An apply stamp, or None when it is missing or unreadable: a torn file reads as 'no apply recorded', not a crash."""
    try:
        data = read_json(path)
    except (ValueError, OSError):
        return None
    return data if isinstance(data, dict) else None


def git(root, *args, check=True, raw=False):
    # A missing object in a partial clone is unknown here. Never fetch it or
    # invoke the transport's credential helper while reporting local state.
    env = dict(os.environ, GIT_NO_LAZY_FETCH='1', GIT_ALLOW_PROTOCOL='', GIT_TERMINAL_PROMPT='0')
    return subprocess.run(['git', '--no-optional-locks', '-c', 'core.fsmonitor=false', *args],
                          cwd=root, capture_output=True, text=not raw, errors=None if raw else 'backslashreplace',
                          stdin=subprocess.DEVNULL, check=check, env=env)


def head(root):
    return git(root, 'rev-parse', '--verify', 'HEAD').stdout.strip()


def repo_info(root):
    # Do not let git refresh/hash the vault or the local password script.
    status = git(root, 'status', '--porcelain', '--untracked-files=normal', '--', '.',
                 ':(exclude)group_vars/all/vault.yml', ':(exclude)secrets/vault.yml', ':(exclude)scripts/vault-pass.sh',
                 ':(exclude)vault-pass.sh')
    # What the checkout guard accepts untracked (agent files in .claude/, Fedora's empty toolbox lock) is not a local
    # change here either.
    # (git quotes an unusual name)
    entries = [entry for entry in status.stdout.splitlines()
               if not entry.startswith(('?? .claude/', '?? ".claude/'))]
    if entries == ['?? toolbox/'] and sibling('parse-config')._toolbox_lock_only(Path(root), 'toolbox'):
        entries = []
    return {'path': str(root), 'head': head(root), 'dirty_tree': bool(entries)}


def config_hash(root):
    config = root / 'config.yml'
    try:
        if config.is_symlink():
            raise StateError('refusing a symlinked config.yml')
        return hashlib.sha256(config.read_bytes()).hexdigest()
    except OSError:
        return None


@lru_cache(maxsize=1)
def vars_loader():
    return sibling('parse-config')._VarsLoader


@lru_cache(maxsize=1)
def yaml_module():
    try:
        import yaml
    except ImportError:
        raise StateError('machine state needs Python 3 with PyYAML (in .venv or system python3)') from None
    return yaml


def parse_yaml(content):
    return yaml_module().load(content, Loader=vars_loader())


def key_settings(root):
    """The public settings that decide which vault fields an apply reads (rollout.needs_key), or None when unreadable."""
    try:
        return {**rollout.load_yaml(root / 'default.config.yml', parser=parse_yaml),
                **rollout.load_yaml(root / 'config.yml', parser=parse_yaml)}
    except rollout.RolloutError:
        return None


def chunk_needs_key(catalog, enabled, name, settings, linux):
    """Whether the chunk's apply asks for a touch here; with unreadable settings, whether it ever can."""
    if settings is None:
        return bool(catalog[name].get('secrets', False))
    return rollout.needs_key(catalog, enabled, name, settings, linux)


def selection(root):
    # Check the parsing dependency here, before rollout wraps YAML errors.
    yaml_module()
    return rollout.resolve(root / 'group_vars/all/rollout.yml', root / 'config.yml', parser=parse_yaml)


def repo_enabled(value, settings):
    # Ansible rejects exactly false (including numeric zero). A plain string
    # stays a string unless the entry explicitly uses the bool filter.
    if isinstance(value, str) and '{{' in value:
        match = re.fullmatch(r'\s*{{\s*(repo_\w+)(\s*\|\s*bool)?\s*}}\s*', value)
        if not match or match[1] not in settings:
            return None
        value = settings[match[1]]
        if '{{' in str(value):
            return None
        if match[2]:
            return str(value).lower() in ('true', 'yes', 'on', '1')
    return value != False  # noqa: E712 - mirrors rejectattr('enabled', 'equalto', false)


def repos_present(root):
    """Read git_repos and opt-in notes clone destinations, without using remotes."""
    settings = {}
    for filename in ('roles/git_repos/defaults/main.yml', 'roles/notes/defaults/main.yml', 'group_vars/all/repos.yml',
                     'group_vars/all/local_repos.yml', 'group_vars/all/vars.yml', 'default.config.yml', 'config.yml'):
        path = root / filename
        if path.is_symlink():
            return 'UNKNOWN', 'repo settings unavailable (symlink)'
        settings.update(rollout.load_yaml(path, parser=parse_yaml))
    home = Path.home()
    base = str(settings['git_repos_base_dir']).replace("{{ ansible_facts['user_dir'] }}", str(home))
    base = Path(base).expanduser()
    if not base.is_relative_to(home) or '..' in base.parts or '{{' in str(base):
        return 'UNKNOWN', 'cannot resolve repo base directory'
    category = settings.get('git_repos_category_filter', "{{ repo_category | default('') }}")
    if category == "{{ repo_category | default('') }}":
        category = settings.get('repo_category')
    profile = 'work' if settings.get('profile') == 'work' else 'personal'
    categories = [category] if category else settings[f'git_repos_{profile}_categories']
    entries = settings['git_repos_list']
    categories_known = isinstance(categories, list) and all(isinstance(c, str) and '{{' not in c for c in categories)
    selection_uncertain = not categories_known
    unresolved = False
    if not isinstance(entries, list):
        # Only expand this role's concatenation and scalar substitutions. Never
        # evaluate arbitrary Jinja from a config or print repo URLs on error.
        unresolved = entries != '{{ git_repos_public + (git_repos_local | default([])) }}'
        entries = settings.get('git_repos_public', []) + settings.get('git_repos_local', [])
    missing = []
    total = 0
    present = 0
    destinations = []
    for entry in entries:
        if categories_known and entry.get('category') not in categories:
            continue
        enabled = repo_enabled(entry.get('enabled', True), settings)
        if enabled is False:
            continue
        selection_uncertain |= enabled is None
        total += 1
        dest = re.sub(r'{{\s*dotfiles_github_user\s*}}', lambda _: str(settings.get('dotfiles_github_user', 'CHANGE_ME')),
                      entry['dest'])
        relative = Path(dest)
        if not relative.name or relative.is_absolute() or '..' in relative.parts or '{{' in dest or not dest.isprintable():
            unresolved = True
            continue
        destinations.append(base / relative)
    if str(settings.get('notes_enabled', False)).lower() in ('true', 'yes', 'on', '1'):
        total += 1
        dest = str(settings['notes_repo_path']).replace("{{ ansible_facts['user_dir'] }}", str(home))
        dest = re.sub(r'{{\s*notes_repo_name\s*}}', lambda _: str(settings['notes_repo_name']), dest)
        path = Path(dest).expanduser()
        if not path.name or not path.is_absolute() or '..' in path.parts or '{{' in dest or not dest.isprintable():
            unresolved = True
        else:
            destinations.append(path)
    for dest in destinations:
        try:
            if clone_present(dest):
                present += 1
            else:
                missing.append(dest.name)
        except (FileNotFoundError, NotADirectoryError):
            missing.append(dest.name)
        except OSError:
            return 'UNKNOWN', 'cannot inspect repo destinations'
    evidence = f'{present}/{total} repos present'
    if missing:
        evidence += '; missing: ' + ', '.join(missing)
    if unresolved or (selection_uncertain and missing):
        return 'UNKNOWN', evidence + '; repo selection unresolved'
    return ('UNKNOWN' if not total else 'FAIL' if missing else 'PASS'), evidence


def clone_present(destination):
    marker = destination / '.git'
    mode = marker.stat().st_mode
    if stat.S_ISDIR(mode):
        return True
    if stat.S_ISREG(mode):
        with marker.open(encoding='utf-8', errors='replace') as stream:
            line = stream.readline().rstrip('\r\n')
        return line.startswith('gitdir: ') and bool(line[8:]) and (destination / line[8:]).is_dir()
    return False


def targets_for(target, names, catalog, enabled, linux, tags, skipped):
    # verify-ansible-args.sh adds rollout.py skip-tags to the recipe's literal selectors.
    excluded = set(rollout.skip_tags(catalog, enabled)) | set(rollout.not_here(catalog, enabled, linux)) | skipped
    if names:
        for name in names:
            rollout.require_enabled(catalog, enabled, name)
        wanted = names
    elif not tags and target in ('all', 'update', 'offline'):
        wanted = enabled
    elif tags:
        wanted = set()
        for tag in tags - skipped:
            if tag == 'system':
                wanted.update(n for n in enabled if n.startswith('sys_'))
            else:
                wanted.update(TAG_CHUNKS.get(tag, (tag,)))
    else:
        raise StateError(f'no chunk selection for target {target}')
    if 'become' in skipped:
        excluded.update(n for n in enabled if n.startswith('sys_') or not catalog[n].get('nosudo', True))
    return [name for name in enabled if name in wanted and name not in excluded]


def selected(root, target, names, wrapper_args):
    """The catalog, the chunks one make target touches, and its tag selectors."""
    catalog, enabled = selection(root)
    linux = rollout.host_is_linux()
    selectors = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    selectors.add_argument('--tags', action='append', default=[])
    selectors.add_argument('--skip-tags', action='append', default=[])
    options, _ = selectors.parse_known_args(wrapper_args)
    tags = {tag for group in options.tags for tag in group.split(',')}
    skipped = {tag for group in options.skip_tags for tag in group.split(',')}
    if not wrapper_args and not names and target not in ('all', 'update', 'offline'):
        # Standalone stamp calls predate --wrapper-args. Make always supplies its
        # actual arguments, including targets such as containers that vary by OS.
        tags = {'minimal': {'dotfiles', 'ssh', 'git_repos'}, 'container': {'distrobox'},
                'container-rebuild': {'distrobox'}, 'repos': {'git_repos'}}.get(
                    target, {'git_repos'} if target.startswith('repos-') else {target})
        if not any(tag == 'system' or tag in TAG_CHUNKS or tag in catalog for tag in tags):
            raise StateError(f'no chunk selection for target {target}')
        if target in ('minimal', 'dotfiles', 'ssh', 'repos', 'notes', 'codex', 'container', 'container-rebuild') or (
                target == 'containers' and not linux) or target.startswith('repos-'):
            skipped.add('become')
    chunks = targets_for(target, names, catalog, enabled, linux, tags, skipped)
    return catalog, chunks, tags, skipped, linux


def chunk_paths(entry):
    return [*entry.get('paths', []), *SHARED_PATHS,
            ':(exclude)group_vars/all/rollout.yml', ':(exclude)group_vars/all/vault.yml', ':(exclude)secrets/vault.yml']


def known_commit(root, sha):
    return bool(re.fullmatch(r'[0-9a-f]{4,64}', sha)) and not git(
        root, 'cat-file', '-e', sha + '^{commit}', check=False).returncode


def commits(root, revisions):
    """(commit, (author, author time, subject), commit time) for each commit in a revision range."""
    output = git(root, 'log', '--format=%H%x00%ae%x00%at%x00%ct%x00%s', revisions).stdout
    return [(commit, (author, authored, subject), int(committed)) for commit, author, authored, committed, subject
            in (line.split('\0') for line in output.split('\n') if line)]


def patch_ids(root, revisions):
    """Whitespace-sensitive patch ids by commit. Older Git without --verbatim falls back to the content check."""
    patches = git(root, 'log', '--format=%H', '-p', '--no-merges', '--no-renames', '--no-ext-diff', '--no-textconv',
                  revisions, raw=True).stdout
    result = subprocess.run(['git', 'patch-id', '--verbatim'], cwd=root, input=patches, capture_output=True)
    if result.returncode:
        return {}
    return {commit: patch for patch, commit in (line.split() for line in result.stdout.decode().splitlines())}


def missing_changes(root, sha, paths):
    """Files under paths where commit sha has changes that HEAD does not."""
    # git cherry ignores meaningful indentation in YAML and Python. Confirm its matches before accepting a rebase.
    candidates, absent = set(), set()
    for line in git(root, 'cherry', 'HEAD', sha).stdout.splitlines():
        sign, commit = line.split()
        (candidates if sign == '-' else absent).add(commit)
    confirmed = True
    if candidates:
        present = set(patch_ids(root, sha + '..HEAD').values())
        applied = patch_ids(root, 'HEAD..' + sha)
        confirmed = all(applied.get(commit) in present for commit in candidates)
    # A genuinely different patch may be a later revision: amend and rebase keep author, author time and subject.
    revised = {}
    for _, key, committed in commits(root, sha + '..HEAD'):
        revised[key] = max(committed, revised.get(key, committed))
    if confirmed and all(key in revised and revised[key] >= committed
                         for commit, key, committed in commits(root, 'HEAD..' + sha) if commit in absent):
        return []
    # Otherwise compare content: merging sha into HEAD must add nothing here.
    merge = git(root, 'merge-tree', '--write-tree', 'HEAD', sha, check=False)
    # Without a merge result (unrelated history, git before 2.38) any difference counts.
    other = merge.stdout.split('\n', 1)[0] if merge.returncode in (0, 1) else sha
    changes = git(root, 'diff', '--name-only', '--no-renames', '--no-ext-diff', '--no-textconv', '-z',
                  'HEAD', other, '--', *paths).stdout
    return [path if path.isprintable() else ascii(path) for path in changes.split('\0') if path]


def undone_by_apply(root, directory, target, names, wrapper_args=()):
    """(chunk, last run, files) for each chunk this checkout would roll back.

    The last run that reached Ansible counts, failed and partial ones too: any of them can have written files.
    """
    if '--check' in wrapper_args:
        return []
    catalog, chunks, *_ = selected(root, target, names, wrapper_args)
    found = []
    for name in chunks:
        stamp = read_stamp(directory / 'applied' / (name + '.json')) or {}
        last = stamp.get('last_attempt') or stamp.get('last_success')
        if not last:
            continue
        if not known_commit(root, last['sha']):
            print(f"WARN: {name} was last applied at {last['sha'][:8]}, unknown to git here; "
                  'cannot tell whether this checkout is older', file=sys.stderr)
            continue
        files = missing_changes(root, last['sha'], chunk_paths(catalog[name]))
        if files:
            found.append((name, last, files))
    return found


def guard(root, directory, target, names, wrapper_args):
    """Exit status 3 refuses the run; ALLOW_OLDER=1 rolls back on purpose."""
    found = undone_by_apply(root, directory, target, names, wrapper_args)
    allowed = os.environ.get('ALLOW_OLDER') == '1'
    for name, last, files in found:
        print(f"{'WARN' if allowed else 'ERROR'}: this checkout lacks changes applied to {name} "
              f"at {last['sha'][:8]} ({last.get('time', 'unknown time')}): "
              f"{', '.join(files[:3])}{' ...' if len(files) > 3 else ''}", file=sys.stderr)
    if not found or allowed:
        return 0
    print('Applying would roll them back. Bring that commit into this checkout (fetch, rebase). To roll back '
          'on purpose, or if the changes were merged in a revised form, add ALLOW_OLDER=1.', file=sys.stderr)
    return 3


def write_stamps(root, directory, target, exit_code, names, wrapper_args=()):
    from importlib.metadata import PackageNotFoundError, version
    digest = config_hash(root)
    catalog, chunks, tags, skipped, linux = selected(root, target, names, wrapper_args)
    # These aliases select whole chunks. Other role aliases cover only fragments
    # (e.g. claude omits codex and antigravity; git_repos omits notes).
    whole = set(names) | (set(chunks) if not tags else tags & set(catalog))
    for tag in tags & {'desktop', 'ssh', 'system'}:
        whole.update(n for n in chunks if (tag == 'system' and n.startswith('sys_'))
                     or n in TAG_CHUNKS.get(tag, ()))
    if target == 'minimal':
        whole.clear()
    if target == 'offline':
        whole.difference_update({'packages', 'agents', 'distrobox'})
    if target.startswith('repos-'):
        whole.discard('repos')
    repo = repo_info(root)
    try:
        ansible_version = version('ansible-core')
    except PackageNotFoundError:
        ansible_version = None
    skips_root = 'become' in skipped or (target == 'apply' and os.environ.get('NOSUDO') == '1')
    attempt = dict(sha=repo['head'], dirty_tree=repo['dirty_tree'], host=socket.gethostname(), covered=chunks,
                   os=platform.system(), config_sha256=digest, ansible_core=ansible_version,
                   target=target, exit_code=exit_code, nosudo=skips_root,
                   nokey=('secret' in skipped or os.environ.get('NOKEY') == '1'))
    # Serialize the read/modify/write so a concurrent failure cannot erase a success.
    private_dir(directory)
    with locked_directory(directory / 'applied'):
        attempt['time'] = utc_now()
        for name in chunks:
            path = directory / 'applied' / (name + '.json')
            old = read_stamp(path) or {}  # a torn stamp must not stop the apply that would replace it
            success = attempt
            if exit_code or name not in whole:
                success = old.get('last_success')
                if success and 'schema' not in old:
                    # Before schema 1 the only provable covered chunk was the file's own.
                    success['host'] = success.pop('hostname', success.get('host', 'unknown'))
                    success['covered'] = [name]
                    success['time'] = success['time'].replace('+00:00', 'Z')
            stamp = dict(schema=1, chunk=name, last_attempt=attempt, last_success=success)
            # A NOSUDO or NOKEY apply must not erase the last apply that ran the root or secret tasks.
            full = success is attempt
            for field, skipped_part in (('last_root_success', attempt['nosudo']), ('last_key_success', attempt['nokey'])):
                kept = old.get(field) or capability_success(old, field)
                stamp[field] = success if full and not skipped_part else kept
                # A later NOSUDO apply replaces last_attempt, so keep the owner's failed apply in a field of its own
                # until the next full success.
                failed = field.replace('success', 'failure')
                if not skipped_part:
                    # only a full success clears it: a run of part of the chunk says nothing about the rest
                    stamp[failed] = attempt if exit_code else (None if full else old.get(failed))
                elif old.get(failed):
                    stamp[failed] = old[failed]
            atomic_write(path, json.dumps(stamp, indent=2) + '\n')


def capability_success(stamp, field):
    """The last apply that ran the root (last_root_success) or secret (last_key_success) tasks. Stamps from before the
    fields existed, or rewritten by an older checkout, only have last_success, which counts when it recorded that it skipped
    neither (a missing flag counts as skipped: the part is then listed, never hidden)."""
    if not stamp:
        return None
    if field in stamp:
        return stamp[field]
    success = stamp.get('last_success')
    skipped = 'nosudo' if field == 'last_root_success' else 'nokey'
    return success if success and success.get(skipped) is False else None


DATA_ONLY = ('default.config.yml',)  # files that matter only as parsed data: a comment edit changes nothing applied


def typed(data):
    """Parsed YAML as text that keeps each value's type."""
    return json.dumps(data, sort_keys=True, default=lambda value: f'{type(value).__name__}:{value!r}',
                      ensure_ascii=False)


@lru_cache(maxsize=64)
def same_data(root, sha, path, text):
    """True when a DATA_ONLY file parses to the same data at the commit as its checkout text."""
    if path not in DATA_ONLY:
        return False
    old = git(root, 'show', f'{sha}:{path}', check=False)
    if old.returncode:
        return False
    try:
        # typed: 1, 1.0 and true compare equal in Python, but Ansible may read them differently (mixed-type keys: changed)
        return typed(parse_yaml(old.stdout)) == typed(parse_yaml(text))
    except Exception:  # noqa: BLE001 - unparsable either side: count it as changed
        return False


def tracked_changes(root, sha, specs):
    """Tracked files under the pathspecs that differ from the commit, less DATA_ONLY files whose data is unchanged."""
    out = git(root, 'diff', '--name-only', '--no-renames', '--no-ext-diff', '--no-textconv', '-z', sha, '--', *specs).stdout
    names = [name for name in out.split('\0') if name]
    for path in DATA_ONLY:
        if path in names:
            try:
                text = (Path(root) / path).read_text(errors='strict')
            except (OSError, ValueError):
                continue  # deleted or unreadable: a change
            if same_data(str(root), sha, path, text):
                names.remove(path)
    return names


def changed_since(root, sha, specs):
    """True when a tracked file under the pathspecs differs from the commit, or an untracked one exists."""
    if tracked_changes(root, sha, specs):
        return True
    return any(git(root, 'ls-files', '--others', '--exclude-standard', '-z', '--', *specs).stdout.split('\0'))


def common_claims(catalog):
    """Catalog `paths` entries that most chunks list (pre-flight, vars.yml, common task files): every chunk depends on
    them, so a change there is a shared change, not a change to the chunk that happens to list it."""
    counts = Counter(path for entry in catalog.values() for path in dict.fromkeys(entry.get('paths', [])))
    # default.config.yml changes the effective config without touching config.yml's hash, so it stays the chunks' own
    return frozenset(path for path, count in counts.items()
                     if count >= 3 and 2 * count > len(catalog) and path != 'default.config.yml')


def shared_files(root, sha, common=frozenset()):
    """Sorted names of the shared files that changed since a commit (what makes a part 'shared'), tracked ones only."""
    excluded = chunk_paths({})[len(SHARED_PATHS):]
    out = git(root, 'diff', '--name-only', '--no-renames', '--no-ext-diff', '--no-textconv', '-z', sha, '--',
              *SHARED_PATHS, *sorted(common), *excluded, check=False).stdout
    return sorted(name for name in out.split('\0') if name)


def pending_part(root, config_sha, entry, stamp, field, wanted, common=frozenset()):
    """Why the root (or key) part of a chunk still needs the owner, or None when it does not: 'never' (no apply that ran it
    succeeded: none recorded or a later one failed), 'owned' (a file of the chunk changed since), 'config'
    (config.yml changed since, and no file of the chunk) or 'shared' (only a file all chunks share
    changed: site.yml, common/, group_vars/all/*.yml, or a path most chunks list). Chunks
    nobody has applied here at all are not pending but unknown (the caller counts them apart)."""
    if not wanted or not stamp:
        return None
    done = capability_success(stamp, field)
    if done is None or not known_commit(root, done['sha']):
        return 'never'
    attempt = stamp.get('last_attempt') or {}
    skipped = 'nosudo' if field == 'last_root_success' else 'nokey'
    failures = [stamp.get(field.replace('success', 'failure'))]
    if attempt.get('exit_code') and attempt.get(skipped) is False:
        failures.append(attempt)
    if any(f and f.get('time', '') >= done.get('time', '') for f in failures):
        return 'never'  # the owner's later apply failed part-way: what it changed is unknown
    excluded = chunk_paths({})[len(SHARED_PATHS):]
    own = [path for path in entry.get('paths', []) if path not in common]
    if field == 'last_root_success':  # files that only tasks without root read (the catalog's user_paths) leave it done
        own += [':(exclude)' + path for path in entry.get('user_paths', [])]
    if changed_since(root, done['sha'], [*own, *excluded]):
        return 'owned'  # a file the catalog gives this chunk alone or to few others (agents claims its own role files)
    if config_sha != done['config_sha256']:
        return 'config'  # after 'owned', so that a config change never hides a change to the chunk's own files
    return 'shared' if changed_since(root, done['sha'], [*SHARED_PATHS, *sorted(common), *excluded]) else None


def drift(root, current_head, config_sha, entry, stamp):
    if not stamp:
        return []
    reasons = []
    attempt = stamp['last_attempt']
    if attempt['exit_code'] != 0:
        reasons.append(f"last apply failed at {attempt['sha'][:7]} rc={attempt['exit_code']}")
    success = stamp['last_success']
    if success is None:
        return reasons
    if success.get('dirty_tree'):
        reasons.append('applied from a dirty tree')
    sha = success['sha']
    if not known_commit(root, sha):
        reasons.append(f'apply commit {sha[:8]} unknown to git')
    else:
        paths = chunk_paths(entry)
        changes = ''.join(name + '\0' for name in tracked_changes(root, sha, paths))
        changes += git(root, 'ls-files', '--others', '--exclude-standard', '-z', '--', *paths).stdout
        if changes:
            shared, owned = [], []
            for path in dict.fromkeys(changes.rstrip('\0').split('\0')):
                group = shared if (path in ('site.yml', 'ansible.cfg') or path.startswith(('common/', 'collections-dist/'))
                                   or Path(path).match('group_vars/all/*.yml')) else owned
                display = path if path.isprintable() else ascii(path)
                group.append('shared: ' + display if group is shared else display)
            files = owned[:2 if shared else 3]
            reasons.append('changed since apply: ' + ', '.join(files + shared[:3 - len(files)]))
    if config_sha != success['config_sha256']:
        reasons.append('config.yml changed since apply')
    return reasons


def run_group(command, timeout):
    """subprocess.run in its own process group, so that a timeout can stop smoke-test.sh's children too. A new
    group no longer gets the signals sent to ours (Ctrl-C, the auto-apply job's group TERM), so on those, as on a
    timeout, kill the group before exiting."""
    def stop(signum, frame):
        raise SystemExit(128 + signum)

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGHUP)
                if signal.getsignal(sig) is not signal.SIG_IGN}  # nohup stays nohup
    try:
        with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, start_new_session=True) as proc:
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except BaseException:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):  # macOS: EPERM for a group of exited processes
                    pass
                proc.wait()  # not communicate(): a child in a session of its own may hold the pipes open
                raise
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


def smoke_results(root, names):
    if not names:
        return {'results': []}
    command = [str(root / 'scripts/smoke-test.sh'), '--json', '--only', ','.join(names)]
    proc = run_group(command, SMOKE_TIMEOUT)
    # --only returns 1 for any non-PASS, including a selected check that didn't run.
    if proc.returncode not in (0, 1):
        raise StateError(f'smoke-test.sh exited {proc.returncode}')
    return json.loads(proc.stdout)


def smoke_checks(payload):
    results = {}
    for row in payload['results']:
        status = row['status']
        detail = row.get('detail', '')
        if status in ('WARN', 'FAIL') and ROOT_WARN.search(detail):
            status = 'ROOT-UNKNOWN'
        elif status == 'PASS' and NO_EVIDENCE.search(detail):
            status = 'N/A'
        elif status == 'SKIP':
            status = 'UNKNOWN'
        elif status not in ('PASS', 'FAIL', 'WARN'):
            raise StateError(f'unrecognized smoke status {status!r}')
        results[row['name']] = dict(status=status, detail=detail)
    return results


def age_seconds(then, now):
    return (datetime.fromisoformat(now.replace('Z', '+00:00')) -
            datetime.fromisoformat(then.replace('Z', '+00:00'))).total_seconds()


def age_text(seconds):
    for unit, scale in [('d', 86400), ('h', 3600), ('m', 60), ('s', 1)]:
        if seconds >= scale or scale == 1:
            return f'{int(seconds) // scale}{unit}'


def smoke_max_age_seconds():
    """Age limit on reused check results: MACHINE_STATE_SMOKE_MAX_AGE minutes (default 30; inf is unlimited). Junk and nan
    fall back to the default instead of crashing the run."""
    try:
        minutes = float(os.environ.get('MACHINE_STATE_SMOKE_MAX_AGE', '30'))
    except ValueError:
        minutes = 30.0
    return (minutes if minutes == minutes else 30.0) * 60


def cached_smoke(directory, now, root, repo_head, digest):
    limit = smoke_max_age_seconds()
    try:
        cache = read_json(directory / 'smoke.json')
        if (cache and cache.get('sha') == repo_head and cache.get('path') == str(root)
                and 'config_sha256' in cache and cache['config_sha256'] == digest
                and 0 <= age_seconds(cache['time'], now) < limit):
            if isinstance(cache['selected'], list) and isinstance(cache['smoke']['results'], list):
                return cache
    except (KeyError, TypeError, ValueError):
        # A missing timestamp or an incomplete JSON document cannot establish freshness.
        pass
    return None


OWNER_SMOKE_MAX_AGE = 60  # seconds the owner check results are reused, if no stamp changed meanwhile


PENDING_WHY = {  # evidence text for pending_part's reasons
    'never': 'no complete apply with {part} yet: the last ones ran without it or failed, or ran at a commit this checkout no longer has',
    'owned': "the chunk's files changed since the apply with {part}",
    'config': 'config.yml changed since the apply with {part}',
    'shared': 'only shared files changed since the apply with {part}',
}


def owner_chunks(catalog, enabled, linux, settings):
    """Enabled chunks whose apply asks the owner for root or the key here: the ones owner-todo has to judge."""
    na = rollout.not_here(catalog, catalog, linux)
    return [n for n in enabled if n not in na and rollout.checks_for(catalog[n], linux)
            and (rollout.needs_sudo(catalog[n], linux) or chunk_needs_key(catalog, enabled, n, settings, linux))]


def owner_marks(directory, names):
    marks = {}
    for name in names:
        try:
            marks[name] = (directory / 'applied' / (name + '.json')).stat().st_mtime_ns
        except FileNotFoundError:
            marks[name] = 0
    return marks


def iso_epoch(text):
    return datetime.fromisoformat(text.replace('Z', '+00:00')).timestamp()


def merged_quick_smoke(directory, now, root, repo_head, digest, catalog, enabled):
    """The cached smoke results for the quick view, trusted chunk by chunk. Each saved run records every chunk's apply-stamp
    mark from before it started; a chunk's results count only while its mark is unchanged (an apply since could have fixed or
    broken them: the chunk then reads as unchecked). `make owner-todo`'s run (owner-smoke.json) is laid over the saved smoke
    run when it is newer. Returns a cache dict like cached_smoke's, or None when no result survives."""
    linux = rollout.host_is_linux()
    na = rollout.not_here(catalog, catalog, linux)
    owners = {}
    for name in enabled:
        if name not in na:
            for check in rollout.checks_for(catalog[name], linux):
                owners.setdefault(check, []).append(name)
    marks = owner_marks(directory, list(dict.fromkeys(n for chunks in owners.values() for n in chunks)))

    def valid(recorded):
        return {check for check, chunks in owners.items() if all(recorded.get(n) == marks[n] for n in chunks)}

    results, selected, when = [], [], None
    base = cached_smoke(directory, now, root, repo_head, digest)
    if base:
        good = valid(base['marks'] if isinstance(base.get('marks'), dict) else {})
        results = [row for row in base['smoke']['results'] if row['name'] in good]
        selected = [check for check in base['selected'] if check in good]
        when = base['time'] if results or selected else None
    try:
        saved = read_json(directory / 'owner-smoke.json')
        limit = smoke_max_age_seconds()
        if (isinstance(saved, dict) and saved.get('sha') == repo_head and saved.get('config_sha256') == digest
                and isinstance(saved['smoke']['results'], list) and isinstance(saved['selected'], list)
                and isinstance(saved['marks'], dict) and 0 <= age_seconds(saved['time'], now) < limit):
            good = valid(saved['marks'])
            fresh = [row for row in saved['smoke']['results'] if row['name'] in good]
            chosen = [check for check in saved['selected'] if check in good]
            if (fresh or chosen) and (when is None or iso_epoch(saved['time']) >= iso_epoch(when)):
                seen = {row['name'] for row in fresh}
                results = [row for row in results if row['name'] not in seen] + fresh
                selected = list(dict.fromkeys(selected + chosen))
                if when is None or not any(row['name'] not in seen for row in results):
                    when = saved['time']  # else some rows are still the older run's: the age shown is the oldest
    except (KeyError, TypeError, ValueError, AttributeError):
        pass  # a missing or torn owner cache is a miss
    if not results:
        return None
    return dict(time=when, sha=repo_head, config_sha256=digest, path=str(root), selected=selected, smoke={'results': results})


def owner_smoke(root, directory, catalog, enabled, repo_head, digest, now):
    """Fresh no-root smoke results for the owner chunks in one smoke run (its start-up costs about as much as all the checks
    together, so one run beats several side by side). Returns a cache dict like cached_smoke's. The result is reused for a
    minute when the commit, config and every owner chunk's stamp are unchanged, so a rerun right after an apply always looks
    again. A run that fails or times out leaves the checks out (they read UNKNOWN)."""
    linux = rollout.host_is_linux()
    names = owner_chunks(catalog, enabled, linux, key_settings(root))
    selected = list(dict.fromkeys(c for n in names for c in rollout.checks_for(catalog[n], linux)))
    marks = owner_marks(directory, names)
    cache_path = directory / 'owner-smoke.json'
    try:
        saved = read_json(cache_path) or {}
    except ValueError:  # a torn or corrupt cache is a miss
        saved = {}
    if not isinstance(saved, dict):
        saved = {}
    try:
        fresh = (saved.get('sha') == repo_head and saved.get('config_sha256') == digest and saved.get('marks') == marks
                 and saved.get('selected') == selected and 0 <= age_seconds(saved['time'], now) < OWNER_SMOKE_MAX_AGE)
    except (KeyError, TypeError, ValueError, AttributeError):
        fresh = False
    if fresh:
        payload = saved['smoke']
    else:
        try:
            payload = smoke_results(root, selected)
        except (StateError, ValueError, OSError, subprocess.SubprocessError):
            payload = {'results': [], 'failed': True}
        else:
            private_dir(directory)
            atomic_write(cache_path, json.dumps(dict(time=utc_now(), sha=repo_head, config_sha256=digest, marks=marks,
                                                     selected=selected, smoke=payload)) + '\n')
    return dict(time=saved['time'] if fresh else utc_now(), sha=repo_head, config_sha256=digest, path=str(root),
                selected=selected, smoke=payload)


def agents_fingerprint_drift():
    # agent_config_sync.yml records #applied in targets.d/<role>. The hourly sync
    # compares it to its main mirror and writes status for the agent-config-sync
    # smoke probe. Reuse that verdict, including in quick mode, without fetching
    # main or calculating a competing fingerprint against this checkout.
    sync = Path.home() / '.config/laptop-setup/agent-sync'
    try:
        with (sync / 'status').open('rb') as stream:
            if stream.read(6) == b'stale ':
                return ['agent-config-sync fingerprint differs from main']
    except FileNotFoundError:
        pass
    for role in ('claude', 'codex', 'antigravity', 'grok'):
        try:
            with (sync / 'targets.d' / role).open('rb') as manifest:
                if b'#applied=dirty' in manifest.read(4096).splitlines():
                    return [f'agent-config-sync fingerprint recorded dirty for {role}']
        except FileNotFoundError:
            pass
    return []


MARKETPLACE_STALE_SECONDS = 2 * 3600


def marketplace_clone_note(now, settings=None, linux=True):
    """How long ago the default Claude home's claude-skills marketplace clone was last fetched (the newer mtime of
    .git/FETCH_HEAD and .git/HEAD; read-only, no network, no git), for the agents chunk's detail. Informational:
    the refresh job (claude-marketplace-refresh.timer on Linux, its LaunchAgent on macOS) keeps it under 30 minutes, so
    more than 2 hours reads as stale, unless claude_marketplace_refresh_enabled is false in the settings (then nothing
    refreshes it and it is not called stale). It never makes the chunk pending. None when the home has no clone."""
    git_dir = Path.home() / '.claude/plugins/marketplaces/claude-skills/.git'
    stamps = []
    for name in ('FETCH_HEAD', 'HEAD'):
        try:
            stamps.append((git_dir / name).stat().st_mtime)
        except OSError:
            pass
    if not stamps:
        return None
    then = datetime.fromtimestamp(max(stamps), timezone.utc).isoformat()
    age = max(0, age_seconds(then, now))
    note = f'claude-skills clone last fetched {age_text(age)} ago'
    if age > MARKETPLACE_STALE_SECONDS:
        value = str((settings or {}).get('claude_marketplace_refresh_enabled', True)).lower()
        # the role's `| bool`: only these read as on; a template string cannot be told from here, so it reads as on
        if '{{' not in value and value not in ('true', 'yes', 'on', '1'):
            note += ' (claude_marketplace_refresh_enabled is off: nothing refreshes it between sessions)'
        else:
            job = 'claude-marketplace-refresh.timer' if linux else 'claude-marketplace-refresh LaunchAgent'
            note += f' (stale: the 30-minute {job} should keep it under 30m)'
    return note


def classify(name, stamp, checks, changes, quick, needs_sudo=True):
    """State, evidence, and the command that can settle an unresolved state."""
    plan = 'make plan CHUNK=' + name
    apply = plan + ' then make apply CHUNK=' + name + ('' if needs_sudo else ' NOSUDO=1')
    # Missing macOS check results also use N/A, but only an explicit smoke PASS
    # with a non-applicable detail establishes that nothing is configured.
    if checks and all(c['status'] == 'N/A' and NO_EVIDENCE.search(c['detail']) for c in checks.values()):
        details = dict.fromkeys(c['detail'] for c in checks.values())
        return 'N/A', 'nothing configured: ' + '; '.join(details), ''
    statuses = {n: c['status'] for n, c in checks.items()}
    failed = [n for n, s in statuses.items() if s == 'FAIL']
    warned = [n for n, s in statuses.items() if s == 'WARN']
    root_only = [n for n, s in statuses.items() if s == 'ROOT-UNKNOWN']
    missing = [n for n, s in statuses.items() if s == 'UNKNOWN']
    reasons = list(changes)
    if failed:
        reasons.append('failed checks: ' + ', '.join(failed))
    if warned:
        reasons.append('warning checks: ' + ', '.join(warned))
    if reasons:
        return ('DIRTY' if stamp or changes else 'PENDING'), '. '.join(reasons), apply
    success = stamp and stamp.get('last_success')
    last_applied = (f"last applied {success['time']} at {success['sha'][:8]}; no no-root check"
                    if success else 'no no-root check')
    if quick:
        if success:
            return 'UNKNOWN', last_applied, plan
        return 'UNKNOWN', 'not checked (quick)', 'make state'
    if missing:
        reason = 'checks unavailable: ' + ', '.join(missing)
        return 'UNKNOWN', reason + f'. {plan} shows changed=0 if applied', plan
    passed = 'PASS' in statuses.values()
    if root_only and not (success and passed):
        if success:
            return 'UNKNOWN', last_applied, plan
        if name.startswith('sys_'):
            command = 'sudo scripts/smoke-test.sh --system-only --only ' + ','.join(root_only)
            return 'UNKNOWN', 'only root-readable checks: ' + command, command
        return 'UNKNOWN', f'checks need root. {plan} shows changed=0 if applied', plan
    if passed:
        if success:
            evidence = 'apply stamp, checks passed'
            if root_only:
                evidence = '1 check needs root' if len(root_only) == 1 else f'{len(root_only)} checks need root'
            return 'APPLIED', evidence, ''
        return 'APPLIED', 'inferred from checks (no apply stamp)', ''
    return 'UNKNOWN', last_applied, plan


def chunk_rows(root, directory, catalog, enabled, repo_head, digest, now, quick, smoke=None):
    linux = rollout.host_is_linux()
    na = rollout.not_here(catalog, catalog, linux)
    active = {n: rollout.checks_for(catalog[n], linux) for n in enabled if n not in na}
    selected = dict.fromkeys(check for names in active.values() for check in names)
    if smoke:
        cache = smoke
    elif quick:
        cache = cached_smoke(directory, now, root, repo_head, digest) if smoke is None else None  # False: merged, none valid
    else:
        marks = owner_marks(directory, [n for n in enabled if n not in na])  # taken before the run: an apply during it shows
        payload = smoke_results(root, selected)
        cache = dict(time=utc_now(), sha=repo_head, config_sha256=digest, path=str(root), marks=marks,
                     selected=list(selected), smoke=payload)
    results = smoke_checks(cache['smoke']) if cache else {}
    if not quick and not smoke:
        private_dir(directory)
        atomic_write(directory / 'smoke.json', json.dumps(cache) + '\n')
    common = common_claims(catalog)
    settings = key_settings(root)
    rows = []
    for name, entry in catalog.items():
        stamp = read_stamp(directory / 'applied' / (name + '.json'))
        checks = {}
        pending = False
        secret_pending = False
        root_why = key_why = None
        root_unapplied = False
        verify_checks = len(rollout.checks_for(entry, linux))
        key_needed = False
        shared_names = {'root': [], 'key': []}
        checked_at = now
        if name in na:
            state, evidence, command = 'N/A', 'Linux-only chunk', ''
        elif name not in enabled:
            state, evidence, command = 'OFF', 'disabled in rollout_enable', ''
        else:
            notes = []
            if cache:
                for n in active[name]:
                    ran = not cache['smoke'].get('failed')  # a run that failed returned nothing for any check
                    missing = 'N/A' if not linux and ran and n in cache['selected'] else 'UNKNOWN'
                    checks[n] = results.get(n, dict(status=missing, detail='not returned by smoke check'))
                if active[name]:
                    checked_at = cache['time']
                    if quick:
                        notes.append(f'checks from {age_text(age_seconds(checked_at, now))} ago')
                if name == 'repos':
                    status, observation = repos_present(root)
                    checks['repos-present'] = dict(status=status, detail=observation)
                    notes.append(observation)
            changes = drift(root, repo_head, digest, entry, stamp)
            if name == 'agents':
                changes += agents_fingerprint_drift()
                clone_note = marketplace_clone_note(now, settings, linux)
                if clone_note:
                    notes.append(clone_note)
            state, evidence, command = classify(name, stamp, checks, changes, cache is None, rollout.needs_sudo(entry, linux))
            if notes:
                evidence = '. '.join([evidence, *notes])
            success = stamp and stamp['last_success']
            root_why = None if state == 'N/A' else pending_part(root, digest, entry, stamp, 'last_root_success',
                                                                rollout.needs_sudo(entry, linux), common)
            pending = root_why is not None
            # No apply recorded yet, so pending_part cannot say: the first apply with NOSUDO leaves its root tasks to the owner
            root_unapplied = not stamp and state != 'N/A' and rollout.needs_sudo(entry, linux)
            if pending:
                evidence += f'. root tasks pending ({PENDING_WHY[root_why].format(part="root")})'
            key_needed = state != 'N/A' and chunk_needs_key(catalog, enabled, name, settings, linux)
            key_why = pending_part(root, digest, entry, stamp, 'last_key_success', key_needed, common) if key_needed else None
            secret_pending = key_why is not None
            if secret_pending:
                evidence += f'. secret tasks pending ({PENDING_WHY[key_why].format(part="key")})'
            for part, why, field in (('root', root_why, 'last_root_success'), ('key', key_why, 'last_key_success')):
                done = capability_success(stamp, field) if why == 'shared' else None
                if done:  # per part: the root and key applies can sit at different commits
                    shared_names[part] = shared_files(root, done['sha'], common)
        rows.append(dict(name=name, state=state, evidence=evidence, next=command, checked_at=checked_at,
                         stamp=stamp, checks=checks, inferred=(state == 'APPLIED' and not (stamp and stamp.get('last_success'))), root_pending=pending, secret_pending=secret_pending,
                         root_why=root_why, root_unapplied=root_unapplied, verify_checks=verify_checks, key_why=key_why,
                         key_needed=key_needed, shared_files=shared_names))
    return rows


def summary_text(rows, counts):
    parts = []
    for state in ('PENDING', 'DIRTY'):
        if counts[state]:
            names = [row['name'] for row in rows if row['state'] == state]
            parts.append(f'{len(names)} {state.lower()} (' + ', '.join(names) + ')')
    if counts['UNKNOWN']:
        parts.append(f"{counts['UNKNOWN']} unknown")
    if not parts:
        parts.extend(f'{counts[s]} {s.lower()}' for s in ('APPLIED', 'OFF', 'N/A') if counts[s])
    pending = sum(row['root_pending'] for row in rows)
    if pending:
        parts.append(f'{pending} with root tasks pending')
    secret_pending = sum(row.get('secret_pending', False) for row in rows)
    if secret_pending:
        parts.append(f'{secret_pending} with secret tasks pending')
    return short_summary('laptop-setup: ' + ', '.join(parts), 145)


def short_summary(summary, limit):
    """Shorten the longest name list first, retaining counts and the age/HEAD suffix."""
    while len(summary) > limit:
        groups = [m for m in re.finditer(r'\(([^()]*)\)', summary) if m[1] != '...']
        if not groups:
            return summary[:limit - 3] + '...'
        group = max(groups, key=lambda m: len(m[1]))
        names = group[1].removesuffix(', ...').split(', ')[:-1]
        summary = summary[:group.start()] + '(' + ', '.join(names + ['...']) + ')' + summary[group.end():]
    return summary


def label(row):
    suffix = ''
    if row['state'] == 'N/A' and row['evidence'] == 'Linux-only chunk':
        suffix += ' (Linux-only)'
    if row.get('inferred'):
        suffix += ' (inferred from checks)'
    if row.get('root_pending'):
        suffix += ' (root tasks pending)'
    if row.get('secret_pending'):
        suffix += ' (secret tasks pending)'
    return row['state'] + suffix


def text_row(row):
    line = f"{row['name']}  {label(row)}  {row['evidence']}"
    return line + (' -> ' + row['next'] if row['next'] else '')


def markdown(report):
    lines = [report['summary'], '']
    for section in ('chunks', 'host'):
        lines += [f"| {'Chunk' if section == 'chunks' else 'Host check'} | State | Evidence | Next |",
                  '| --- | --- | --- | --- |']
        for row in report[section]:
            cells = (row['name'], label(row), row['evidence'], row['next'])
            lines.append('| ' + ' | '.join(c.replace('|', '\\|').replace('\n', ' ') for c in cells) + ' |')
        lines.append('')
    return '\n'.join(lines)


def report(root, directory, quick, owner=False, save=True):
    digest = config_hash(root)
    catalog, enabled = selection(root)
    repo = repo_info(root)
    now = utc_now()
    smoke = owner_smoke(root, directory, catalog, enabled, repo['head'], digest, now) if owner else None
    if quick and not owner:
        smoke = merged_quick_smoke(directory, now, root, repo['head'], digest, catalog, enabled) or False
    rows = chunk_rows(root, directory, catalog, enabled, repo['head'], digest, now, quick or owner, smoke)
    counts = Counter(row['state'] for row in rows)
    host = host_probes.host_notes()
    result = dict(schema=1, generated_at=utc_now(), repo=repo, hostname=socket.gethostname(), os=platform.system(),
                  host=host, mode='owner' if owner else 'quick' if quick else 'full', summary=summary_text(rows, counts),
                  counts={s: counts[s] for s in STATES}, chunks=rows)
    if quick and not owner:
        result['checks_cached'] = bool(smoke)  # False: no saved check result is still valid, the checks are unread
    if owner:
        result['smoke_failed'] = bool(smoke['smoke'].get('failed'))
    if save and not owner:  # the owner view covers only some chunks: it must not replace the saved whole-machine state
        with locked_directory(directory):
            atomic_write(directory / 'state.md', markdown(result))
            atomic_write(directory / 'state.json', json.dumps(result, indent=2) + '\n')
    return result


def saved_summary(root, directory):
    saved = read_json(directory / 'state.json')
    if saved is None:
        return 'laptop-setup: state never checked; run make state'
    age = age_text(max(0, age_seconds(saved['generated_at'], utc_now())))
    sha = saved['repo']['head']
    current = head(root)
    suffix = f'; checked {age} ago at {sha[:8]}'
    if current != sha:
        suffix += f' (repo now {current[:8]})'
    summary = ' '.join(saved['summary'].splitlines())
    return short_summary(summary, 200 - len(suffix)) + suffix


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    cmd = commands.add_parser('report')
    cmd.add_argument('--json', action='store_true')
    cmd.add_argument('--quick', action='store_true')
    cmd.add_argument('--checkout', type=Path, help='read data for a quick report from this checkout')
    cmd.add_argument('--owner', action='store_true', help='fresh checks for the chunks that need root or the key (owner-todo)')
    cmd.add_argument('--no-save', action='store_true', help='do not replace the saved state (a quick read for a prompt or a bar)')
    commands.add_parser('summary')
    cmd = commands.add_parser('stamp')
    cmd.add_argument('--target', required=True)
    cmd.add_argument('--exit-code', type=int, required=True)
    cmd.add_argument('chunks', nargs='*')
    cmd.add_argument('--wrapper-args', nargs=argparse.REMAINDER, default=[])
    cmd = commands.add_parser('guard')
    cmd.add_argument('--target', required=True)
    cmd.add_argument('chunks', nargs='*')
    cmd.add_argument('--wrapper-args', nargs=argparse.REMAINDER, default=[])
    args = parser.parse_args(argv)
    try:
        if os.geteuid() == 0:
            raise StateError('run as your own user; machine state belongs to the login user')
        directory = state_dir()
        if args.command == 'guard':
            return guard(ROOT, directory, args.target, args.chunks, args.wrapper_args)
        elif args.command == 'summary':
            print(saved_summary(ROOT, directory))
        elif args.command == 'stamp':
            write_stamps(ROOT, directory, args.target, args.exit_code, args.chunks, args.wrapper_args)
        else:
            if args.checkout and (not args.quick or args.owner):
                parser.error('--checkout requires --quick without --owner')
            result = report(args.checkout or ROOT, directory, args.quick, args.owner, not args.no_save)
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                for row in result['chunks'] + result['host']:
                    print(text_row(row))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, rollout.RolloutError, StateError) as error:
        print('ERROR: ' + str(error), file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
