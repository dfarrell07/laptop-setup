#!/usr/bin/env python3
"""make fleet-sign [KEY=key.pub]: the owner's one command per machine for the scheduler and the agent set.
The make target first runs `make pull`, then this script checks the prepared hashes against the todo item. KEY defaults to ~/.ssh/id_ed25519_sk.pub.

Agents stage the unsigned delegate-cron catalog and the agent-swarm spec in ~/.local/state/fleet-staging/{delegate-cron,swarm}/
(they may not write under ~/.config/laptop-setup). This command, run by the owner on a terminal:
  1. reads the staged files ONCE into memory and prints them: the catalog and the spec in full, the swarm prompts in full, every
     file's full sha256, the files it would remove, the key and the config.yml lines it will set; the owner reads this, types
     `yes`, and nothing else is trusted (staging is writable by any process of the same user: what is printed is exactly what is
     installed and signed, and the installed tree is compared with it before and after each signature. On a caught failure
     the previous signed files are restored for each tree whose replacement has not gone live. A same-user process that replaces the tools themselves, or changes a file for
     the instant of a signature and back, cannot be ruled out by a same-user program: the signers' own digest lines at the touch
     are the last check);
     Before that `yes` the staged delegate-cron files are compared, in memory, with what the repository's scripts/stage-delegate-cron.py
     renders for this machine (the generation aside). When they differ (staged before a `make pull`) and this checkout is on main
     with no local change or unpushed commit and not known to be behind, the repository's render is what is shown and signed, and
     staging is written again after the `yes`; in any other checkout a stale or hand-edited staging is refused. The screen names the commit it renders: the
     commit is what to compare with main on GitHub. Only the delegate-cron files are compared: the swarm spec and prompts come from
     the owner's own swarm choices and are compared to nothing, but the spec must pass the check `agent-swarm sign` makes (validate
     at the files level: mode bypass, an unknown key, a missing serial, a file over its size cap or too long a schedule prompt are
     refused here);
  2. sets delegate_cron_enabled, agent_swarm_enabled and the key in agent_swarm_allowed_signers in config.yml, then applies the
     chunks agents, agents_swarm and delegate_cron with NOKEY=1 NOSUDO=1;
  3. installs the displayed swarm files and runs `agent-swarm validate` and `agent-swarm plan --require-apply`. Only after
     those pass does it install the displayed catalog and prompts, holding the scheduler lock during replacement of a
     signed catalog. The lock keeps ticks out until verification or recovery. A hard kill can still interrupt replacement.
  4. runs `delegate-cron check` and `delegate-cron validate` before any touch. A FAIL stops the run. The next commands are
     `delegate-cron sign --expect-sha256 SHA256` (the catalog's sha256 as
     printed above), `verify`, `agent-swarm sign --expect-sha256 DIGEST`, `verify`, `apply`: two touches, back to back. A touch that
     fails (none in time, another key plugged in) is asked for again after Enter, so it does not cost the applies. Last, with no
     touch left, the delegate_cron apply again (it removes the lapse burner once it sees a verified catalog) and `check`. Just
     before each touch the ssh-keygen both signers selected before the yes (shown with its sha256) must still be the same file
     (real path, device, inode, size, mtime, sha256), or nothing more is signed. DIGEST is
     what agent-swarm's own digest function gives for the staged bytes (the repository's copy, computed in this process), shown with
     the spec before the `yes`; the signer refuses, before the touch, a spec with another digest;
  5. verifies both signatures and their digests again and checks the applied snapshot before reporting success.
`make fleet-sign-preview` (`--preview`, no key or touch) runs the same preparation read-only and prints the catalog sha256 and swarm digest
the screen will show (the generation bump included; the staged file's own hash is not that value) and the fleet-post-sign line.
Run it again after any staged edit (a re-run raises the catalog's generation past the installed and accepted one, and past an
unchanged catalog when the scheduler accepted another digest at its generation; a conflict still left is refused before any
touch). Exit status: 0 done, 1 a step failed (the line says which, with its cause above it; the log has the output; config.yml is already updated then,
and a re-run is safe), 2 usage or a refusal before anything changed, 130 ctrl-c (before the yes or at it nothing changed; after it,
the line says where it stopped, as for 1). It needs no root, and the key's touch is the only secret step. It needs PyYAML for the
repository modules it loads (agent-swarm.py, delegate-cron.py, the stager); the make target prefers .venv/bin/python3.
"""
import argparse
from contextlib import closing, ExitStack
from datetime import datetime
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time

DIRS = {'delegate-cron': 'catalog.yml', 'swarm': 'swarm.yml'}
STAGED_BY = {'delegate-cron': 'python3 scripts/stage-delegate-cron.py', 'swarm': 'make fleet-agents CHOICE=... (its usage line names them)'}
CHUNKS = ('agents', 'agents_swarm', 'delegate_cron')
# the roles' own pattern (roles/claude/tasks/delegate_cron.yml, agent_swarm.yml), and no character that could break a YAML string
SIGNER_RE = re.compile(r'^sk-ssh-ed25519@openssh\.com AAAA[A-Za-z0-9+/]+={0,3}(?: [ -~]{1,100})?\Z')
UNSAFE_COMMENT = re.compile(r'''["'\\{}%#]''')
NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]*\Z')  # \Z, not $: a name must not end in a newline
PLACEHOLDER_RE = re.compile(rb'@[A-Za-z][A-Za-z0-9_]+@')
DIR_OVERRIDES = ('delegate_cron_dir', 'agent_swarm_dir', 'agent_fleet_dir')
GENERATION_RE = re.compile(rb'^generation:[ \t]*(\d{1,9})(?!\d)', re.M)
SIGS = {'delegate-cron': 'catalog.yml.sig', 'swarm': 'swarm.sig'}
TOOL_FILES = {'swarm': ('swarm.sig', 'meta.json')}
MAX_FILES = 500
MAX_DEPTH = 3  # prompts/elastic/sub: folders below the main file's directory
MAX_BYTES = 1 << 20
HEARTBEAT = 20.0  # seconds between 'still working' lines while a quiet step runs
ROOT = Path(__file__).resolve().parent.parent


class Refusal(Exception):
    """Something is wrong before any change: exit 2."""


class StepFailed(Exception):
    """A step ran and failed: exit 1."""


class TreeChanged(StepFailed):
    """The installed files of one tree differ from what was shown: a signature made meanwhile cannot be trusted."""

    def __init__(self, message, names):
        super().__init__(message)
        self.names = names


def read_key(arg):
    pub = Path(arg).expanduser()
    if pub.suffix != '.pub':
        pub = pub.with_name(pub.name + '.pub')
    try:
        lines = pub.read_text().splitlines()
    except (OSError, UnicodeDecodeError) as err:
        raise Refusal(f'cannot read the public key {pub}: {err}') from None
    lines = [line.strip() for line in lines if line.strip()]
    if len(lines) != 1 or not SIGNER_RE.match(lines[0]):
        raise Refusal(f'{pub} must hold exactly one sk-ssh-ed25519@openssh.com line (a touch key; the roles accept a comment of '
                      'printable ASCII, up to 100 characters)')
    if UNSAFE_COMMENT.search(' '.join(lines[0].split()[2:])):
        raise Refusal(f'the comment in {pub} holds a quote, backslash, brace, percent or hash sign: shorten it to plain words')
    private = pub.with_suffix('')
    if not private.is_file():
        raise Refusal(f'the key handle {private} is missing (sign needs it next to the .pub file)')
    return lines[0], private


def plain_dir(path, what):
    """Resolve to the path itself: no symbolic link in it, a real directory."""
    try:
        if path.is_symlink() or not path.is_dir():
            raise Refusal(f'{what} {path} is missing or is a symbolic link')
        if path.resolve() != Path(os.path.abspath(path)):
            raise Refusal(f'{what} {path} has a symbolic link on its path')
    except OSError as err:
        raise Refusal(f'{what} {path}: {err}') from None


def read_regular(path, limit=MAX_BYTES):
    """The bytes of a regular file opened without following a symbolic link, at most `limit`."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as err:
        raise Refusal(f'cannot open {path}: {err}') from None
    with os.fdopen(fd, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise Refusal(f'{path} is not a regular file')
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise Refusal(f'{path} is too large')
    return data


def read_staged(home):
    return read_staging(home.resolve() / '.local/state/fleet-staging')


def read_staging(base, trees=DIRS):
    """{'delegate-cron': {'catalog.yml': bytes, 'prompts/x': bytes}, 'swarm': {...}}, each read once."""
    staged = {}
    for name in trees:
        main_file = DIRS[name]
        folder = base / name
        nothing = f'nothing is staged for {name}: run {STAGED_BY[name]}, then this again'
        if not os.path.lexists(folder):
            raise Refusal(f'{folder} is missing: {nothing}')
        plain_dir(folder, 'staging folder')
        files = {}
        def walk_error(err):
            raise Refusal(f'cannot read {err.filename}: {err.strerror}')
        found = []
        for top, dirs, names in os.walk(folder, onerror=walk_error):  # an unreadable folder is an error, never skipped
            found += [Path(top) / name for name in dirs + names]
        for path in sorted(found):
            rel = path.relative_to(folder)
            if path.is_symlink():
                raise Refusal(f'{path} is a symbolic link')
            if path.is_dir():
                if rel.parts[0] != 'prompts' or len(rel.parts) > MAX_DEPTH or not all(NAME_RE.match(p) for p in rel.parts):
                    raise Refusal(f'unexpected folder {path} (only prompts/ and folders in it, such as prompts/elastic/)')
                continue
            if not path.is_file() or (len(rel.parts) > 1 and rel.parts[0] != 'prompts') or len(rel.parts) > MAX_DEPTH + 1 \
                    or not all(NAME_RE.match(part) for part in rel.parts):
                raise Refusal(f'unexpected file {path}')
            if len(rel.parts) == 1 and rel.name != main_file:
                raise Refusal(f'unexpected file {path} (only {main_file} and prompts/ belong here)')
            if len(files) >= MAX_FILES:
                raise Refusal(f'too many files in {folder}')
            files[rel.as_posix()] = read_regular(path)
        if main_file not in files:
            raise Refusal(f'{folder / main_file} is missing: {nothing}')
        staged[name] = files
    return staged


def load_source(name, path):
    """A module of this repository, compiled from the source file's own bytes: an import would run a __pycache__ .pyc that
    matches the source's time and size, and those are gitignored, so no check here would show it."""
    module = importlib.util.module_from_spec(importlib.util.spec_from_file_location(name, path))
    exec(compile(read_regular(path), str(path), 'exec'), module.__dict__)
    return module


agents_tool = load_source('fleet_agents', ROOT / 'scripts/fleet-agents.py')
hashes = load_source('fleet_hashes', ROOT / 'scripts/fleet-hashes-check.py')


def repo_render(root, staged, machine):
    """{relative path: bytes}: what the repository's own scripts/stage-delegate-cron.py renders for `machine` at the staged generation,
    computed in this process."""
    path = root / 'scripts/stage-delegate-cron.py'
    try:
        module = load_source('fleet_sign_stage', path)
        return module.render(machine, module.generation_of(staged['delegate-cron']))
    except (Exception, SystemExit) as err:  # the stager exits with its own message for a prompt it cannot place
        raise Refusal(f'cannot render what the repository stages for {machine} with {path} ({safe(err)}): fix the repository or run '
                      'python3 scripts/stage-delegate-cron.py') from None


def render_differences(want, have):
    """The ways the staged delegate-cron files differ from the repository's render (one line each, empty when equal). Call it on the
    raw staged files: the generation bump is made after it."""
    lines = [f'differs: {rel}' for rel in sorted(want.keys() & have.keys()) if want[rel] != have[rel]]
    lines += [f'missing: {rel}' for rel in sorted(want.keys() - have.keys())]
    lines += [f'not in the repository: {rel}' for rel in sorted(have.keys() - want.keys())]
    return lines


def git_out(root, *argv):
    """(exit status, output) of git in the checkout, with no GIT_* variable from the caller and no fsmonitor program."""
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    try:
        result = subprocess.run(['git', '-C', str(root), '-c', 'core.fsmonitor=false', '--no-optional-locks', *argv], capture_output=True,
                                text=True, env=env, stdin=subprocess.DEVNULL, check=False, timeout=60)
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return 127, ''
    return result.returncode, result.stdout.strip()


def unlisted_changes(root):
    """The files the signing runs on (the stager, its prompts, and the two tools fleet-sign loads for the swarm digest and the ssh-keygen
    choice) that are not what HEAD holds, whatever `git status` says: it leaves out ignored files, files marked assume-unchanged or
    skip-worktree, and with status.showUntrackedFiles=no every new one."""
    stager, prompts = 'scripts/stage-delegate-cron.py', 'roles/claude/files/lapse-prompts'
    tools = ['roles/claude/files/agent-swarm.py', 'roles/claude/files/delegate-cron.py']
    here = [stager, *tools] + sorted(f'{prompts}/{path.name}' for path in (root / prompts).glob('*.txt'))
    code, tree = git_out(root, 'ls-tree', '-r', 'HEAD', '--', stager, *tools, prompts)
    committed = {line.split('\t', 1)[1]: line.split()[2] for line in tree.splitlines() if line.endswith(('.py', '.txt'))}
    hashed, blobs = git_out(root, 'hash-object', '--no-filters', '--', *here)
    if code != 0 or hashed != 0:
        return ['cannot be compared with HEAD']
    found = dict(zip(here, blobs.split()))
    return sorted(rel for rel in committed.keys() | found.keys() if committed.get(rel) != found.get(rel))


def main_age(root):
    """How old this checkout's idea of main is: when origin/main last moved here (its reflog), and the last fetch attempt from this
    checkout, which FETCH_HEAD dates even when it failed or fetched something else."""
    code, moved = git_out(root, 'log', '-g', '-1', '--format=%gd', '--date=format-local:%Y-%m-%d %H:%M', 'refs/remotes/origin/main')
    found = re.search(r'@\{(.+)\}$', moved) if code == 0 else None
    return f'last moved {found.group(1) if found else "at an unknown time"}; {last_fetch(root)}'


def last_fetch(root):
    code, path = git_out(root, 'rev-parse', '--git-path', 'FETCH_HEAD')
    try:
        return 'last fetch attempt here (it may have failed) ' + datetime.fromtimestamp((root / path).stat().st_mtime).strftime('%Y-%m-%d %H:%M') if code == 0 else 'last fetch attempt unknown'
    except OSError:
        return 'no fetch from this checkout since the clone'


def without_toolbox_lock(root, status):
    """`git status --porcelain` without the line for toolbox/ when it holds only the empty migrate.lock that Fedora's toolbox leaves
    in the working directory (the apply tree check in parse-config.py allows exactly that and nothing else)."""
    directory = Path(root) / 'toolbox'
    try:
        only = stat.S_ISDIR(os.lstat(directory).st_mode) and os.listdir(directory) == ['migrate.lock']
        lock = os.lstat(directory / 'migrate.lock') if only else None
    except OSError:
        return status
    if lock is None or not stat.S_ISREG(lock.st_mode) or lock.st_size != 0:
        return status
    return '\n'.join(line for line in status.splitlines() if line != '?? toolbox/')


def checkout_state(root):
    """(what to tell the owner about the checkout, whether it is main as GitHub had it at the last fetch: no local change, no commit
    of its own and none missing). The commit can be compared with main on GitHub from any device; a hash an agent wrote down cannot say more."""
    code, commit = git_out(root, 'log', '-1', '--format=%h of %cs, "%s"')
    if code != 0:
        return f'{root} is not a git checkout that git can read', False
    problems = []
    code, dirty = git_out(root, 'status', '--porcelain')
    dirty = without_toolbox_lock(root, dirty)
    if code != 0 or dirty:
        problems.append('LOCAL CHANGES (' + ', '.join(dirty.split('\n')[:3]) + ')' if dirty else 'git status failed')
    elif hidden := unlisted_changes(root):
        problems.append('LOCAL CHANGES that git status does not list (' + ', '.join(hidden[:3]) + ')')
    code, upstream = git_out(root, 'rev-parse', '--abbrev-ref', '@{upstream}')
    if code != 0 or upstream != 'origin/main':
        problems.append('not tracking origin/main')
    code, counts = git_out(root, 'rev-list', '--left-right', '--count', 'refs/remotes/origin/main...HEAD')
    behind, ahead = counts.split() if code == 0 and len(counts.split()) == 2 else ('?', '?')
    if ahead != '0':
        problems.append(f'{ahead} commit(s) that are not on origin/main')
    text = f'this checkout is at {commit}: ' + ('; '.join(problems) if problems else 'main, with no local change')
    if behind != '0':
        text += f'; {behind} commit(s) behind origin/main (make pull)'
    text += f'; origin/main as this checkout knows it: {main_age(root)}'  # nothing here asks GitHub, so an old one hides newer commits
    return safe(text), not problems and behind == '0'


def check_placeholders(staged):
    for name, files in staged.items():
        for rel, data in files.items():
            found = PLACEHOLDER_RE.search(data)
            if found:
                raise Refusal(f'{name}/{rel} still holds the placeholder {found.group().decode()} (the stager writes none: '
                              'stage again with python3 scripts/stage-delegate-cron.py)')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def installed_path(home, name):
    return home / '.config/laptop-setup' / name


def installed_main(home, name):
    try:
        return (installed_path(home, name) / DIRS[name]).read_bytes()
    except OSError:
        return None


def generation_match(catalog):
    # A longer number must never disappear from the installed floor or be rewritten by prefix.
    if re.search(rb'^generation:[ \t]*\d{10}', catalog, re.M):
        raise Refusal('catalog generation exceeds nine digits')
    return GENERATION_RE.search(catalog)


def bump_generation(home, staged):
    """A catalog with other bytes at a generation the scheduler already took is refused by it: raise the
    staged generation past the installed one, in memory, so what is shown and signed carries it. Returns a note or None."""
    old = installed_main(home, 'delegate-cron')
    catalog = staged['delegate-cron']['catalog.yml']
    now_ = generation_match(catalog)
    if not now_:
        return None  # `delegate-cron validate` reports a catalog without a generation
    floor, why = accepted_floor(home, old)
    generation = int(now_.group(1))
    found = generation_match(old) if old else None
    if found and int(found.group(1)) > generation:
        # an earlier run installed these bytes at a raised generation and stopped before the scheduler took them (a failed
        # step after the install): take that generation back, not one more, so a re-run shows what the preview showed
        same = GENERATION_RE.sub(f'generation: {found.group(1).decode()}'.encode(), catalog, count=1)
        if same == old:
            catalog, generation = same, int(found.group(1))
    held, held_digest = accepted_state(home)
    # equal bytes at the floor need no bump only if the scheduler accepted these very bytes there (or no digest is recorded):
    # another digest at that generation is refused by its verify (delegate-cron.py check_generation)
    other = held == generation and held_digest is not None and held_digest != sha(catalog)
    if floor is None or generation > floor or (old == catalog and generation == floor and not other):
        if catalog is staged['delegate-cron']['catalog.yml']:
            return None
        staged['delegate-cron']['catalog.yml'] = catalog
        if held == generation and held_digest == sha(catalog):  # an earlier run signed it and the scheduler accepted these bytes
            return (f'generation raised from {now_.group(1).decode()} to {generation} (as an earlier run installed it; the scheduler '
                    'accepted this catalog at that generation)')
        return (f'generation raised from {now_.group(1).decode()} to {generation} (as an earlier run installed it; the scheduler '
                'has not taken it yet)')
    if other and generation == floor:
        why = f'the scheduler accepted another catalog at generation {generation}'
    new = floor + 1
    staged['delegate-cron']['catalog.yml'] = GENERATION_RE.sub(f'generation: {new}'.encode(), catalog, count=1)
    return f'generation raised from {now_.group(1).decode()} to {new} ({why})'


def accepted_state(home):
    """(generation, gen_digest) the scheduler's state file holds, each None when absent or not valid."""
    try:
        state = json.loads(read_regular(installed_path(home, 'delegate-cron') / 'state/state.json', 4000000))
        value, digest = state.get('generation'), state.get('gen_digest')
    except (Refusal, ValueError, AttributeError, RecursionError):
        return None, None
    value = value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
    digest = digest if isinstance(digest, str) and re.fullmatch(r'[0-9a-f]{64}', digest) else None
    return value, digest


def accepted_floor(home, old):
    """The highest generation the scheduler would already hold: the installed catalog's and the one in its state file."""
    floors = []
    found = generation_match(old) if old else None
    if found:
        floors.append((int(found.group(1)), f'the installed catalog is generation {found.group(1).decode()}'))
    value, _digest = accepted_state(home)
    if value is not None:
        floors.append((value, f'the scheduler accepted generation {value}'))
    return max(floors) if floors else (None, '')


def generation_conflict(home, catalog):
    """None, or why the scheduler's verify would refuse `catalog` (the bytes to be signed) for its generation, judged as
    delegate-cron.py check_generation does: older than the generation it accepted, or that generation with another digest."""
    try:
        found = generation_match(catalog)
    except Refusal as err:
        return str(err)
    held, held_digest = accepted_state(home)
    if not found or held is None:
        return None
    generation = int(found.group(1))
    if generation < held:
        return (f'catalog generation {generation} is older than the {held} the scheduler accepted: nothing is signed '
                '(run make fleet-sign again, which raises the generation)')
    if generation == held and held_digest is not None and held_digest != sha(catalog):
        return (f'catalog generation {generation} is already used by another catalog the scheduler accepted: nothing is signed '
                '(run make fleet-sign again, which raises the generation)')
    return None


def installed_tree(home, name):
    """{rel: bytes} of the main file and everything under prompts/ that is installed now; a symbolic link is an error."""
    folder = installed_path(home, name)
    found = {}
    if folder.is_symlink():
        raise StepFailed(f'{folder} is a symbolic link')
    if not folder.is_dir():
        return found
    if (folder / 'prompts').is_symlink():
        raise StepFailed(f'{folder / "prompts"} is a symbolic link')

    def walk(top):
        def fail(err):
            raise err
        for current, dirs, names in os.walk(top, onerror=fail, followlinks=False):
            for entry in sorted(dirs) + sorted(names):
                yield Path(current) / entry
    if name == 'delegate-cron':  # the scheduler's own signature, state, results and logs sit beside the catalog: not walked
        paths = [folder / DIRS[name]] + (sorted(walk(folder / 'prompts')) if (folder / 'prompts').is_dir() else [])
    else:
        paths = sorted(walk(folder))
    for path in paths:
        rel = path.relative_to(folder).as_posix()
        if path.is_symlink():
            raise StepFailed(f'{path} is a symbolic link')
        if not path.is_file():
            continue
        if name == 'swarm' and rel in TOOL_FILES['swarm']:
            continue  # the signature and the tool's own record are not part of the spec
        found[rel] = path.read_bytes()
    return found


def stale_files(home, staged):
    """Installed prompt files that staging does not hold: they would be signed unseen, so install removes them."""
    out = {}
    for name, files in staged.items():
        try:
            out[name] = sorted(rel for rel in installed_tree(home, name) if rel not in files)
        except (StepFailed, OSError) as err:
            raise Refusal(f'cannot list the installed {name} files, so the removals cannot be shown: {err}') from None
    return out


def safe(value):
    """One printable line, whatever a file name, a staged value or a message holds: a newline in it could pass for a line of this
    screen. Never a traceback."""
    try:
        text = esc(os.fsencode(str(value)))
    except UnicodeEncodeError:  # a lone surrogate no file system encoding can hold
        text = esc(str(value).encode('utf-8', 'backslashreplace'))
    return text.replace('\n', '\\n').replace('\t', '\\t')


def esc(data):
    """Printable ASCII, newline and tab as they are; any other character is shown as \\xNN, \\uNNNN or \\UNNNNNNNN. What a terminal
    acts on (escape sequences, carriage returns), draws as nothing (zero-width characters, variation selectors, combining marks) or
    draws like an ASCII letter (look-alikes) is thus visible. No file that is signed holds non-ASCII text."""
    text = data.decode('utf-8', errors='backslashreplace')
    return ''.join(ch if ch in '\n\t' or ' ' <= ch <= '~' else
                   f'\\x{ord(ch):02x}' if ord(ch) < 0x100 else f'\\u{ord(ch):04x}' if ord(ch) < 0x10000 else f'\\U{ord(ch):08x}'
                   for ch in text)


def signer_lines(text):
    """The items under agent_swarm_allowed_signers in config.yml text."""
    found, on = [], False
    for line in text.splitlines():
        if re.match(r'^agent_swarm_allowed_signers\s*:', line):
            on = True
        elif on and re.match(r'^\s+-\s', line):
            found.append(line.strip())
        elif on and line.strip() and not line.lstrip().startswith('#'):
            on = False
    return found


def agent_summary(root, files):
    """One line per agent of the staged spec, parsed (machine, name, pair, content class, mode, posture, how it runs, folder), so the owner reads the
    effect and not only the YAML. [] when the spec cannot be parsed: swarm_digest refuses such a spec before the yes."""
    try:
        module = load_source('fleet_sign_agent_swarm', root / 'roles/claude/files/agent-swarm.py')
        data = module.parse_yaml(files.get('swarm.yml', b''))
        lines = []
        for machine, body in (data.get('machines') or {}).items():
            for agent in (body or {}).get('agents') or []:
                if not isinstance(agent, dict):
                    continue
                pair = str(agent.get('pair'))
                posture = agent.get('posture') or ('draft-only' if pair.startswith('claude/') else 'normal')
                runs = [f'inactive schedule {s.get("id")} {s.get("cron")}' for s in agent.get('schedules') or [] if isinstance(s, dict)]
                if agent.get('keepalive'):
                    runs.append('kept running')
                lines.append(f'  {machine}/{agent.get("name")}: {pair}, content {agent.get("content") or agent.get("group")}, mode {agent.get("mode") or "auto"}, posture {posture}, '
                             f'{"; ".join(runs) or "no schedule"}, dir {agent.get("dir")}')
        return [safe(line) for line in lines]
    except Exception:  # an unparsable spec is refused by swarm_digest before the yes
        return []


def show(home, staged, signer, fingerprint, stale, notes, out, signers=(), digests=None, agents=()):
    out(f'Key to trust and sign with: {fingerprint}')
    out(f'  comment: {" ".join(signer.split()[2:]) or "(none)"}')
    out('agent_swarm_allowed_signers after this run (every key here is trusted by the scheduler and the agent set):')
    for line in signers:
        out(f'  {safe(line)}')
    for note in notes:
        out(f'NOTE: {note}')
    for name, files in staged.items():
        out(f'\n=== {name} (installs into ~/.config/laptop-setup/{name}/) ===')
        for rel, data in files.items():
            old = installed_main(home, name) if rel == DIRS[name] else None
            if rel != DIRS[name]:
                try:
                    old = (installed_path(home, name) / rel).read_bytes()
                except OSError:
                    old = None
            state = 'new' if old is None else ('same' if old == data else 'changed')
            out(f'  {state:8} {sha(data)}  {len(data):7} B  {rel}')
        for rel in stale[name]:
            out(f'  REMOVE   {safe(rel)} (installed, not staged)')
        if name == 'delegate-cron' and 'swarm' in (digests or {}):
            out(f'  catalog sha256       {sha(files[DIRS[name]])}')
        if name in (digests or {}):
            out(f'  digest   {digests[name]}  (the signing step is refused for any other)')
        if name == 'swarm':
            out(f'  agents in the staged spec ({len(agents)}; the YAML below is what is signed):' if agents else '  agents in the staged spec: none')
            for line in agents:
                out(line)
        for rel in [DIRS[name]] + [rel for rel in files if rel != DIRS[name]]:
            out(f'\n--- {name}/{rel} ---\n{esc(files[rel])}\n--- end {rel} ---')
    out('\n=== in short (everything above is what is installed and signed) ===')
    for note in notes:
        out(f'NOTE: {note}')
    out(f'agents: {len(agents)}')
    for line in agents:
        out(line)
    out('\nconfig.yml: delegate_cron_enabled: true, agent_swarm_enabled: true, and this key in agent_swarm_allowed_signers')
    out('On yes this run does the rest itself, nothing for you to apply: it applies '
       f'{", ".join(CHUNKS)} (NOKEY=1 NOSUDO=1), installs exactly the above, validates, and asks for two touches.')


def set_bool(text, key):
    pattern = re.compile(rf'^{re.escape(key)}:.*$', re.M)
    found = pattern.findall(text)
    if len(found) > 1:
        raise Refusal(f'{key} appears {len(found)} times in config.yml: keep one and run this again')
    if found:
        return pattern.sub(f'{key}: true', text, count=1)
    return text + ('' if text.endswith('\n') or not text else '\n') + f'{key}: true\n'


def add_signer(text, signer):
    """Add the key to agent_swarm_allowed_signers; refuse a form this cannot edit safely."""
    hand = 'agent_swarm_allowed_signers in config.yml is in a form this command does not edit: add the key by hand'
    if re.search(r'^agent_fleet_allowed_signers\s*:', text, re.M):
        raise Refusal('config.yml still sets agent_fleet_allowed_signers (the old name): rename it to agent_swarm_allowed_signers')
    blob = signer.split()[1]
    lines = text.splitlines(keepends=True)
    keys = [i for i, line in enumerate(lines) if re.match(r'^agent_swarm_allowed_signers\s*:', line)]
    item = f'  - "{signer}"\n'
    if not keys:
        return text + ('' if text.endswith('\n') or not text else '\n') + 'agent_swarm_allowed_signers:\n' + item
    if len(keys) > 1:
        raise Refusal(hand)
    i = keys[0]
    if lines[i].split(':', 1)[1].split('#', 1)[0].strip() not in ('', '[]'):
        raise Refusal(hand)
    last = i
    j = i + 1
    gap = False
    while j < len(lines):
        line = lines[j]
        if not line.strip():
            gap = True
        elif re.match(r'^\s+-\s', line):
            if gap:
                raise Refusal(hand)
            item = line[:len(line) - len(line.lstrip())] + f'- "{signer}"\n'
            if blob in line:
                return text
            last = j
        elif line.strip() and not line.lstrip().startswith('#'):
            if line.startswith('-') or re.match(r'^\s+\S', line):
                raise Refusal(hand)
            break
        j += 1
    if not lines[last].endswith('\n'):
        lines[last] += '\n'
    rest = lines[i].split(':', 1)[1].strip()
    rest = rest[2:].strip() if rest.startswith('[]') else rest
    lines[i] = 'agent_swarm_allowed_signers:' + (' ' + rest if rest.startswith('#') else '') + '\n'
    lines.insert(last + 1, item)
    return ''.join(lines)


def read_config(config):
    if config.is_symlink():
        raise Refusal(f'{config} is a symbolic link: replace it with a regular file')
    if not config.is_file():
        raise Refusal(f'{config} does not exist (a fresh checkout has none): create it (at least `profile: work` or `profile: personal`), then run again')
    try:
        text = config.read_bytes().decode('utf-8')
    except UnicodeDecodeError:
        raise Refusal(f'{config} is not valid UTF-8: fix or recreate it') from None
    for key in DIR_OVERRIDES:
        if any(key in line for line in text.splitlines() if not line.lstrip().startswith('#')):
            raise Refusal(f'config.yml sets {key}: the tools would sign a folder other than the one this installs into; '
                          'remove it or install by hand')
    return text


def atomic_write(target, data, mode):
    """Write next to target under a fresh random name (mode 0600 from the start), then rename over it."""
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name + '.fleet-sign.')
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())  # config.yml has no other copy: a power cut must not leave it empty
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def config_after(text, signer):
    """config.yml as a run leaves it (both switches on, the key trusted); the refusals of a config this cannot edit are made here."""
    switches = ('delegate_cron_enabled', 'agent_swarm_enabled')
    new = add_signer(set_bool(set_bool(text, switches[0]), switches[1]), signer)
    try:
        expected = agents_tool.parsed_config(text)
        after = agents_tool.parsed_config(new)
        shown = agents_tool.parsed_config('keys:\n' + '\n'.join(signer_lines(new)))['keys']
    except agents_tool.Refusal as err:
        raise Refusal(str(err)) from None
    for key in DIR_OVERRIDES:
        if key in expected:  # YAML also accepts escapes in quoted keys
            raise Refusal(f'config.yml sets {key}: remove it or install by hand')
    keys = expected.setdefault('agent_swarm_allowed_signers', [])
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        raise Refusal('config.yml needs a list of signer keys')
    if not any(k.split()[:2] == signer.split()[:2] for k in keys):
        expected['agent_swarm_allowed_signers'] = keys + [signer]
    expected.update(dict.fromkeys(switches, True))
    try:
        matches = agents_tool.same_config(after, expected)
    except agents_tool.Refusal as err:
        raise Refusal(str(err)) from None
    if not matches or shown != expected['agent_swarm_allowed_signers'] or any(after.get(k) is not True for k in switches):
        raise Refusal('cannot safely edit config.yml: set the switches and signer by hand')
    return new


def write_config(config, text, new):
    with closing(agents_tool.lock_staging(config.parent, 'config.yml edit')):
        if read_config(config) != text:
            raise Refusal('config.yml changed since review: review it again')
        if new != text:
            atomic_write(config, new.encode(), config.stat().st_mode & 0o777)


def swarm_digest(root, files, home=None, notes=None):
    """The digest agent-swarm signs for the staged spec (sha256 over swarm.yml and each prompt it names), computed in this process
    from the bytes the owner is shown, with the repository's own agent-swarm.py (the file the agents_swarm chunk installs): no
    temporary folder, no installed tool, so it works on a first provision. `sign --expect-sha256` then refuses before the touch any
    spec with another digest, an installed tool that differs from the repository's included. It needs PyYAML (the make target
    prefers .venv/bin/python3); without it, or for a spec the module cannot read, the command refuses before the yes."""
    path = root / 'roles/claude/files/agent-swarm.py'
    try:
        module = load_source('fleet_sign_agent_swarm', path)
    except Exception as err:
        raise Refusal(f'cannot load {path} to compute the spec digest ({safe(err)}): run with a Python that has PyYAML, '
                      f'such as .venv/bin/python3 scripts/fleet-sign.py --key ...') from None
    try:
        raw = files['swarm.yml']
        data = module.parse_yaml(raw)
        refs = module.prompt_refs(data)
    except Exception as err:  # the module's SwarmError for a spec it cannot parse
        raise Refusal(f'the staged swarm.yml cannot be read: {safe(err)}') from None
    missing = [rel for rel in refs if rel not in files]
    if missing:
        raise Refusal(f'the staged swarm.yml names prompts that are not staged: {safe(", ".join(missing))}')
    big = [rel for rel, body in files.items() if rel in refs + ['swarm.yml'] and len(body) > module.MAX_FILE]
    if big:  # load_spec's read cap, which the files-level validate does not repeat
        raise Refusal(f'agent-swarm would refuse the staged swarm file(s) over {module.MAX_FILE} bytes: {safe(", ".join(sorted(big)))}')
    try:  # the check `agent-swarm sign` makes (validate at the files level, no host checks): a spec it would refuse is no spec to sign
        spec = module.Spec(None, data, {'swarm.yml': raw, **{rel: files[rel] for rel in refs}}, None)
        report, _ = module.validate(data, spec, {'home': os.path.realpath(home or Path.home())}, module.FILES)
    except Exception as err:
        raise Refusal(f'the staged swarm.yml cannot be checked: {safe(err)}') from None
    if report.errors:
        more = f' (+{len(report.errors) - 3} more)' if len(report.errors) > 3 else ''
        raise Refusal(f'agent-swarm would refuse the staged swarm spec: {safe("; ".join(report.errors[:3]))}{more}')
    if notes is not None:
        notes.extend(safe(warning) for warning in report.warnings)
    real = os.path.realpath(home or Path.home())
    try:
        why = module.floor_error(module.serial_of(spec), spec.digest, module.serial_floor(
            {'state_dir': f'{real}/.local/state/agent-swarm', 'allowed_signers': f'{real}/.local/libexec/agent-swarm/allowed_signers'}))
    except (module.SwarmError, OSError) as err:
        why = err
    if why:
        raise Refusal(f'agent-swarm apply here would refuse the staged swarm spec: {safe(why)}')
    return spec.digest


def signing_keygen(root):
    """The one ssh-keygen both touches use, checked in this process before the yes: the catalog signer's trusted selection
    (trusted_ssh_keygen(sign=True) in the repository's delegate-cron.py, the file the delegate_cron chunk installs) and the swarm
    signer's (the same name in agent-swarm.py). Refused when either cannot pick one, or when they differ (on macOS a package
    manager's copy, which can use a security key, against Apple's, which cannot)."""
    picked = {}
    for tool in ('delegate-cron', 'agent-swarm'):
        path = root / f'roles/claude/files/{tool}.py'
        try:
            module = load_source(f'fleet_sign_{tool.replace("-", "_")}_keygen', path)
            select = module.trusted_ssh_keygen
        except Exception as err:
            raise Refusal(f'cannot load the trusted ssh-keygen selection of {tool} sign from {path} ({safe(err)}): run with a Python '
                          'that has PyYAML, such as .venv/bin/python3 scripts/fleet-sign.py --key ...') from None
        try:
            picked[tool] = select(sign=True)
        except Exception as err:  # the tool's own CronError or SwarmError
            raise Refusal(f'{tool} sign has no trusted ssh-keygen: {safe(err)}') from None
    if picked['delegate-cron'] != picked['agent-swarm']:
        raise Refusal(f'the two signatures would use different ssh-keygen copies (catalog {safe(picked["delegate-cron"])}, swarm '
                      f'{safe(picked["agent-swarm"])}): nothing is signed until both select the same one')
    return picked['delegate-cron']


def keygen_identity(selected):
    """What the selected ssh-keygen is now: the path as selected, its real path, (st_dev, st_ino, st_size, st_mtime_ns) of that
    file and its sha256. OSError when it cannot be read."""
    real = os.path.realpath(selected)
    digest = hashlib.sha256()
    with open(real, 'rb') as handle:
        st = os.fstat(handle.fileno())
        for block in iter(lambda: handle.read(1 << 20), b''):
            digest.update(block)
    return {'selected': selected, 'path': real, 'stat': (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns),
            'sha256': digest.hexdigest()}


def check_keygen(identity):
    """Just before a touch: the ssh-keygen both signers selected is still the file that was checked before the yes."""
    try:
        now_ = keygen_identity(identity['selected'])
    except OSError as err:
        raise StepFailed(f'cannot read the selected ssh-keygen {safe(identity["selected"])}: {safe(err)}; nothing more '
                         'is signed') from None
    if now_ != identity:
        raise StepFailed(f'the selected ssh-keygen {safe(identity["selected"])} changed since the check before the yes '
                         f'(now {safe(now_["path"])}, sha256 {now_["sha256"]}): nothing more is signed')


def install(home, staged, stale):
    base = home / '.config/laptop-setup'
    try:
        for name, files in staged.items():
            folder = base / name
            for parent in (base.parent, base, folder, folder / 'prompts'):
                if parent.is_symlink():
                    raise StepFailed(f'{parent} is a symbolic link')
            (folder / 'prompts').mkdir(parents=True, exist_ok=True)
            for part in (base, folder, folder / 'prompts'):
                part.chmod(0o700)
            for rel, data in files.items():
                target = folder / rel
                for parent in target.parents:
                    if parent == folder:
                        break
                    if parent.is_symlink():
                        raise StepFailed(f'{parent} is a symbolic link')
                target.parent.mkdir(parents=True, exist_ok=True)
                for parent in target.parents:
                    if parent == folder:
                        break
                    parent.chmod(0o700)
                if target.is_symlink():
                    raise StepFailed(f'{target} is a symbolic link')
                atomic_write(target, data, 0o600)
            for rel in stale[name]:  # exactly the files that were listed before the yes
                (folder / rel).unlink(missing_ok=True)
    except OSError as err:
        raise StepFailed(f'install: {err}') from None
    verify_installed(home, staged)


def write_staging(home, want):
    """Make the staged delegate-cron files exactly `want`, the render the owner was shown: the checkout may have moved on since."""
    folder = home / '.local/state/fleet-staging/delegate-cron'
    try:
        for rel in read_staged(home)['delegate-cron'].keys() - want.keys():  # it refuses a link anywhere below
            (folder / rel).unlink()
        for rel, data in want.items():
            (folder / rel).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_write(folder / rel, data, 0o600)
    except (OSError, Refusal) as err:
        raise StepFailed(f'stage again: {err}') from None


def verify_installed(home, staged):
    """The installed trees are exactly what the owner was shown."""
    bad, why = [], []
    for name, files in staged.items():
        try:
            same = installed_tree(home, name) == files
            problem = f'the installed {name} files differ from what was shown (changed by another process?): run again'
        except (OSError, StepFailed) as err:
            same, problem = False, f'cannot read the installed {name} files: {err}'
        if not same:
            bad.append(name)
            why.append(problem)
    if bad:  # every changed tree is named, so each one's signature can go
        raise TreeChanged('; '.join(why), bad)


def last_task(logpath):
    """The newest ansible TASK line in the step log, so a long quiet apply shows where it is."""
    try:
        with open(logpath, 'rb') as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 20000))
            tail = handle.read().decode('utf-8', 'replace')
    except OSError:
        return ''
    found = re.findall(r'^TASK \[([^\]\n]{1,120})\]', tail, re.M)
    return safe(found[-1]) if found else ''


def step_lines(logpath, start):
    """The non-empty lines a quiet step wrote to the log from offset `start`."""
    try:
        with open(logpath, 'rb') as handle:
            handle.seek(start)
            return [line.rstrip() for line in handle.read().decode('utf-8', 'replace').splitlines() if line.strip()]
    except OSError:
        return []


def cause_lines(lines):
    """Why a quiet step failed: its FAIL, ERROR or fatal lines, else its last ones."""
    named = [line for line in lines if re.match(r'(FAIL|ERROR|NOT TRUSTED|fatal:|error:)', line)]
    return [safe(line[:300]) for line in (named[:4] or lines[-3:])]


def run(step, argv, log, env, cwd=None, interactive=False, out=print):
    log.write(f'\n== {step}: {" ".join(argv)}\n')
    log.flush()
    start = os.fstat(log.fileno()).st_size
    try:
        if interactive:  # the touch prompt and what the signer prints (generation, digest) go to the terminal
            result = subprocess.run(argv, env=env, cwd=cwd, stdin=None, stdout=None, stderr=None, check=False)
            code = result.returncode
        else:  # its output goes to the log, so say every HEARTBEAT seconds that it is alive and where it is
            started = time.monotonic()
            child = subprocess.Popen(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
            while True:
                try:
                    code = child.wait(timeout=HEARTBEAT)
                    break
                except subprocess.TimeoutExpired:
                    where = last_task(log.name)
                    out(f'fleet-sign:   still working on {step}, {int(time.monotonic() - started)}s so far'
                        + (f' (at: {where})' if where else '') + ': no touch needed yet')
    except OSError as err:
        raise StepFailed(f'{step}: {err}') from None
    except BaseException:  # Ctrl-C and the like: do not leave the step running
        if not interactive and 'child' in locals():
            child.kill()
            child.wait()
        raise
    if code != 0:
        for line in [] if interactive else cause_lines(step_lines(log.name, start)):
            out(f'fleet-sign:   | {line}')
        failure = StepFailed(f'{step} exited {code}')
        failure.code = code
        raise failure
    return [] if interactive else step_lines(log.name, start)


def ready_to_sign(home, staged, keygen, cron, root):
    """Just before each try of a touch: the ssh-keygen both signers selected is still that file, and for the catalog the scheduler
    has not accepted another one at its generation meanwhile."""
    try:
        if signing_keygen(root) != keygen['selected']:
            raise StepFailed('ssh-keygen selection changed since review')
    except Refusal as err:
        raise StepFailed(str(err)) from None
    check_keygen(keygen)
    conflict = generation_conflict(home, staged['delegate-cron']['catalog.yml']) if cron else None
    if conflict:
        raise StepFailed(conflict)


TOUCH_TRIES = 3
NO_SIGNATURE = 3  # exit status of `delegate-cron sign` and `agent-swarm sign` when ssh-keygen got no signature from the key


def sign_step(step, argv, log, env, cwd, out, ask, check, ready, touch):
    """One signature. The key waits about half a minute for its touch, and the applies before it take minutes: a signer that fails is
    run again when the owner presses Enter, up to TOUCH_TRIES times, and any other answer stops the run. Both signers exit
    NO_SIGNATURE when the key gave none; any other exit is a refusal that no touch cures and stops at once. The question has no
    deadline: at the second touch the lapse burner runs beside the scheduler while it waits, which costs budget and nothing else.
    check: the installed files are still the shown ones, just before each try and after it (a changed tree means the signature is
    not to be trusted). ready: the rest that must hold just before each try."""
    for attempt in range(1, TOUCH_TRIES + 1):
        check()
        ready()
        try:
            run(step, argv, log, env, cwd=cwd, interactive=True, out=out)
        except StepFailed as err:
            code = getattr(err, 'code', None)  # None: the signer could not be started
            if code != NO_SIGNATURE:
                out(f'fleet-sign: the signer refused (exit {code}); the lines above say why' if code else f'fleet-sign: {safe(err)}')
                raise
            if attempt == TOUCH_TRIES:
                raise
            try:
                answer = ask(f'fleet-sign: no signature for touch {touch} of 2 (try {attempt} of {TOUCH_TRIES}): it came too late, '
                             'or ssh-keygen refused the key (its line is above). Press Enter to try this touch again, or type stop: ')
            except EOFError:
                raise err from None
            if answer.strip():
                raise
        else:
            check()
            return


BURNER_STEP = 'make apply CHUNK=delegate_cron NOKEY=1 NOSUDO=1'


def remove_burner(make, logpath, env, root, out):
    """The delegate_cron apply that takes the lapse burner away once the catalog is verified, for a run that ends before its own."""
    out('fleet-sign: apply delegate_cron again: the scheduler is live, so the lapse burner has to go (no touch) ...')
    with open(logpath, 'a', opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW, 0o666)) as log:
        run('apply delegate_cron again', [make, *BURNER_STEP.split()[1:]], log, env, cwd=root, out=out)


def burner_note(interrupted, remove):
    """(note, interrupted): what the last line says of the lapse burner when the catalog went live and the run ended before the apply
    that removes it, and whether the owner has pressed ctrl-c, now or before."""
    if not interrupted:  # after a ctrl-c nothing more is started
        try:
            remove()
            return '; the apply that removes the lapse burner has run', False
        except KeyboardInterrupt:
            interrupted = True
        except (StepFailed, OSError):
            pass
    return (f'; the lapse burner may still run beside the scheduler until `{BURNER_STEP}` has run (no touch; the burner line of '
            '`make fleet-post-sign` says whether it is gone)'), interrupted


def scheduler_note(home, env):
    """What the last line says when the scheduler took a catalog before and refuses what a stopped run left installed."""
    if accepted_state(home)[0] is None:
        return ''
    try:
        result = subprocess.run([str(home / '.local/bin/delegate-cron'), 'verify'], env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                check=False, timeout=60)
    except (OSError, subprocess.SubprocessError, KeyboardInterrupt):
        return ''
    return ('; the scheduler is stopped: it starts nothing until the catalog that is installed now is signed, which the next '
            '`make fleet-sign` does') if result.returncode else ''


def swarm_floor_refusal(argv, env, cwd, log):
    """Why `agent-swarm apply` would refuse the installed spec (`plan --require-apply` exits nonzero then; an older tool without the flag
    exits 2, so it refuses too), or None only when that plan exits 0. Run before the first
    touch, so a stale serial never costs a catalog signature that goes live without its swarm."""
    log.write(f'\n== agent-swarm plan (serial floor): {" ".join(argv)}\n')
    try:
        result = subprocess.run(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=300)
    except (OSError, subprocess.SubprocessError) as err:
        return f'agent-swarm plan could not run: {safe(err)}'
    log.write(result.stdout + result.stderr)
    log.flush()
    found = re.search(r'apply will refuse this spec: (.*)', result.stderr)
    if result.returncode != 0:  # the verdict is the exit status (--require-apply); the warning only says why
        why = safe(found.group(1))[:300] if found else safe((result.stderr.strip().splitlines() or ['no output'])[-1])[:200]
        return f'agent-swarm plan --require-apply exited {result.returncode}: {why}'
    return None


def prepare(home, root, as_main=False):
    """What the owner is shown and what gets signed, from the staging folders as they are now: (staged, notes, digests, the
    render to stage after the yes, or None). The render of a clean main and the generation bump are applied in memory,
    so every hash here is of the bytes that would be installed. fleet-sign and --preview both run exactly this. as_main (--as-main,
    a preview only): the checkout is a copy of a commit of main, so staging that is older is rendered as on a clean main."""
    staged = read_staged(home)
    notes = []
    machine = 'macos' if sys.platform == 'darwin' else 'linux'  # the stager's own default
    where, on_main = checkout_state(root)
    notes.append(where)
    want = repo_render(root, staged, machine)
    if checkout_state(root) != (where, on_main):  # what is said of the commit must hold for what was rendered from it
        raise Refusal('the checkout changed while it was read: nothing changed here, run the same command again')
    differ = render_differences(want, staged['delegate-cron'])
    on_main = on_main or as_main
    restage = bool(differ) and on_main
    more = f' (+{len(differ) - 5} more)' if len(differ) > 5 else ''
    if differ and not on_main:
        raise Refusal(f'the staged delegate-cron files are not what the repository renders for {machine} (hand-edited, or '
                      f'staged before the repository changed): {safe("; ".join(differ[:5]))}{more}. '
                      f'Only a clean, current main is staged again by itself, and {where}. Get it there (make pull), or run '
                      'python3 scripts/stage-delegate-cron.py to stage this checkout as it is')
    if restage:
        staged['delegate-cron'] = dict(sorted(want.items()))
        notes.append(f'the staged delegate-cron files were not what this checkout renders for {machine} ({safe("; ".join(differ[:5]))}'
                     f'{more}): shown here is the checkout\'s own render, and a run stages it again after the yes')
    else:
        notes.append(f'the staged delegate-cron files equal what the repository renders for {machine} (the generation aside)')
    bumped = bump_generation(home, staged)
    if bumped:
        notes.append(bumped)
    conflict = generation_conflict(home, staged['delegate-cron']['catalog.yml'])
    if conflict:
        raise Refusal(conflict)
    check_placeholders(staged)
    digests = {'swarm': swarm_digest(root, staged['swarm'], str(home), notes)}
    selected = signing_keygen(root)
    try:
        digests['keygen'] = keygen_identity(selected)
    except OSError as err:
        raise Refusal(f'cannot read the selected ssh-keygen {safe(selected)}: {safe(err)}') from None
    notes.append(f'both signatures use {safe(selected)} (selected by both tools, unchanged between the check and each touch; '
                 f'sha256 {digests["keygen"]["sha256"]})')
    return staged, notes, digests, want if restage else None


def post_sign_line(catalog_sha, swarm_digest_):
    return f'make fleet-post-sign CATALOG={catalog_sha} SWARM={swarm_digest_}'


def preview(home, root, out, as_main=False):
    """The values `make fleet-sign` would show for the staging as it is now, and the fleet-post-sign line it would print. Reads only: no
    key, no touch, no install, no config.yml write."""
    try:
        # the refusals a real run makes before it shows anything, with a stand-in key (none of them depend on which key)
        config_after(read_config(root / 'config.yml'), 'ssh-sk-placeholder PREVIEWKEYPLACEHOLDER preview')
        staged, notes, digests, _restage = prepare(home, root, as_main)
    except Refusal as err:
        out(f'fleet-sign-preview: refused, as fleet-sign would: {safe(err)}')
        return 2
    except OSError as err:
        out(f'fleet-sign-preview: {safe(err)}')
        return 2
    except KeyboardInterrupt:
        out('')
        out('fleet-sign-preview: nothing changed')
        return 130
    catalog_sha = sha(staged['delegate-cron']['catalog.yml'])
    out('fleet-sign-preview: what `make fleet-sign` would show now (read-only: no key, no touch, nothing installed or written)')
    for note in notes:
        out(f'NOTE: {note}')
    out(f'catalog sha256       {catalog_sha}')
    out(f'swarm signing digest {digests["swarm"]}')
    out(post_sign_line(catalog_sha, digests['swarm']))
    out('the generation bump reads the installed catalog and the scheduler state as they are now; a run after any change there can differ')
    return 0


def main(argv=None, tty=None, ask=input, out=print, home=None, root=None, make='make'):
    parser = argparse.ArgumentParser(prog='fleet-sign', description=__doc__.splitlines()[0])
    parser.add_argument('--key', help='the touch key public file (id_..._sk.pub) next to its handle')
    parser.add_argument('--preview', action='store_true', help='print the catalog sha256, swarm digest and fleet-post-sign line a run would show')
    parser.add_argument('--as-main', action='store_true', help='with --preview: judge this checkout as a clean main (fleet-hashes-check)')
    args = parser.parse_args(argv)
    home = (home or Path.home()).resolve()
    root = root or ROOT
    if os.geteuid() == 0:
        out('fleet-sign: run it as yourself, not root')
        return 2
    if args.preview:
        return preview(home, root, out, args.as_main)
    if args.as_main:
        parser.error('--as-main needs --preview')
    if not args.key:
        parser.error('--key is required (or --preview)')
    tty = (sys.stdin.isatty() and sys.stdout.isatty()) if tty is None else tty
    if not tty:
        out('fleet-sign: needs a terminal: the owner reads what is printed and types yes')
        return 2
    try:
        with closing(agents_tool.lock_staging(home, 'fleet-sign or fleet-ensure-on')), ExitStack() as scheduler:
            return deploy(home, root, args.key, ask, out, make, scheduler)
    except (agents_tool.Refusal, OSError) as err:
        out(f'fleet-sign: {safe(err)}')
        return 2


def roster_note(root, home, staged, enabled):
    module = load_source('fleet_roster', root / 'roles/claude/files/agent-swarm.py')

    def roster(files):
        raw = files['swarm.yml']
        data = module.parse_yaml(raw)
        spec = module.Spec(None, data, {'swarm.yml': raw, **{r: files[r] for r in module.prompt_refs(data)}}, None)
        return spec.digest, {f"{machine}/{a['name']}": module.fingerprint(spec, a, machine)
                             for machine, body in data['machines'].items() for a in body.get('agents') or [] if a.get('keepalive')}

    _, new = roster(staged)
    try:
        digest, old = roster(installed_tree(home, 'swarm'))
    except (KeyError, TypeError, AttributeError, module.SwarmError):
        digest, old = None, {}
    changes = [f'{safe(name)} ' + ('added' if name not in old else 'removed' if name not in new else 'changed')
               for name in sorted(old.keys() | new.keys()) if old.get(name) != new.get(name)]
    note = f'ensure is {"on" if enabled else "off"}, standing roster ' + (', '.join(changes) or 'unchanged')
    if enabled and (changes or not digest or agents_tool.applied_digest(home) != digest):
        raise Refusal(note + ': run make fleet-ensure-off before signing a changed or unverified roster')
    return note


def lock_scheduler(home, stack):
    # A tick takes the same lock before reading the catalog and skips a busy deployment.
    state = installed_path(home, 'delegate-cron') / 'state'
    state.mkdir(mode=0o700, exist_ok=True)
    plain_dir(state, 'scheduler state')
    fd = os.open(state / 'lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    stack.callback(os.close, fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise StepFailed('scheduler is busy: retry when its current tick finishes') from None


def deploy(home, root, key, ask, out, make, scheduler):
    try:
        signer, private = read_key(key)
        config_text = read_config(root / 'config.yml')
        staged, notes, digests, restage = prepare(home, root)
        try:
            pinned = hashes.pins(hashes.default_item())
        except hashes.Unpinned:
            pass
        except hashes.Unknown as err:
            raise Refusal(str(err)) from None
        else:
            now = (sha(staged['delegate-cron']['catalog.yml']), digests['swarm'])
            if hashes.compare(pinned, now, 'this checkout', out):
                return 2
        keygen = digests['keygen']
        # the fingerprint comes from the very ssh-keygen both signers use, never one found through PATH
        result = subprocess.run([keygen['selected'], '-lf', str(private.with_name(private.name + '.pub'))], capture_output=True,
                                text=True, check=False)
        if result.returncode != 0 or not result.stdout.strip():
            raise Refusal(f'{safe(keygen["selected"])} -l cannot read the public key')
        stale = stale_files(home, staged)
        after = config_after(config_text, signer)
        enabled = agents_tool.parsed_switch(after)
        settings = home / '.local/libexec/agent-swarm/settings.json'
        if settings.exists():
            deployed = json.loads(read_regular(settings))
            if not isinstance(deployed, dict):
                raise Refusal(f'invalid swarm settings in {settings}')
            enabled = enabled or deployed.get('ensure_enabled')
        notes.append(roster_note(root, home, staged['swarm'], enabled))
        env = {**os.environ, 'PATH': f'{home}/.local/bin:{os.environ.get("PATH", "")}', 'SSH_ASKPASS_REQUIRE': 'never'}
        show(home, staged, signer, result.stdout.strip(), stale, notes, out, signer_lines(after), digests,
             agents=agent_summary(root, staged['swarm']))
        out('Compare with the todo item (the screen above is long):')  # the same lines show() printed, next to the prompt
        out(f'  catalog sha256       {sha(staged["delegate-cron"]["catalog.yml"])}')
        out(f'  swarm signing digest {digests["swarm"]}')
        out(f'  for reference, not in the todo: ssh-keygen sha256 {keygen["sha256"]}  ({safe(keygen["path"])}, used for both touches)')
        try:
            answer = ask('Type yes to install and sign exactly what is printed above: ').strip()
        except EOFError:
            answer = ''
        except KeyboardInterrupt:
            out('')
            out('fleet-sign: nothing changed')
            return 130
        if answer != 'yes':
            out('fleet-sign: nothing changed (only the whole word yes goes on)')
            return 2
        write_config(root / 'config.yml', config_text, after)
    except (Refusal, agents_tool.Refusal, ValueError, StepFailed) as err:
        out(f'fleet-sign: refused, nothing changed: {safe(err)}')
        return 2
    except OSError as err:
        out(f'fleet-sign: nothing changed: {safe(err)}')
        return 2
    except KeyboardInterrupt:  # while the screen is prepared or printed: nothing has been written yet
        out('')
        out('fleet-sign: nothing changed')
        return 130
    except EOFError:
        out('fleet-sign: nothing changed')
        return 2
    logdir = home / '.cache/laptop-setup/logs'
    log_note = ''
    logpath = logdir / 'fleet-sign-latest.log'
    step = 'start'
    previous = {}
    cron_live = swarm_live = False
    try:
        logdir.mkdir(parents=True, exist_ok=True)
        logpath.unlink(missing_ok=True)  # never through a link someone left there: 'x' creates the file or fails
        with open(logpath, 'x') as log:
            log_note = f'output in {logpath}; '
            if restage:  # fleet-post-sign compares the installed files with staging
                step = 'stage again'
                out(f'fleet-sign: {step} (staging differed from this checkout) ...')
                write_staging(home, restage)
            out(f'fleet-sign: the output of each step goes to {logpath}')
            for chunk in CHUNKS:
                step = f'apply {chunk}'
                out(f'fleet-sign: {step} (no sudo, no touch; can take several minutes on a busy machine) ...')
                run(step, [make, 'apply', f'CHUNK={chunk}', 'NOKEY=1', 'NOSUDO=1'], log, env, cwd=root, out=out)

            def install_tree(name):
                path = installed_path(home, name) / SIGS[name]
                if path.is_file() and not path.is_symlink():
                    if name == 'delegate-cron':
                        lock_scheduler(home, scheduler)
                    previous[name] = installed_tree(home, name), read_regular(path)
                install(home, {name: staged[name]}, stale)

            # Leave the live scheduler alone until the swarm passes its host and serial checks.
            step = 'install'
            install_tree('swarm')
            swarm_tool = str(home / '.local/bin/agent-swarm')
            step = 'agent-swarm validate'
            out(f'fleet-sign: {step} (before any touch) ...')
            for line in run(step, [swarm_tool, 'validate'], log, env, cwd=root, out=out):
                if line.startswith('warning:') and 'trust' in line:
                    out(f'fleet-sign:   | {safe(line[:300])}')
            step = 'agent-swarm plan (serial floor)'
            out(f'fleet-sign: {step} (before any touch) ...')
            why = swarm_floor_refusal([swarm_tool, 'plan', '--require-apply'], env, root, log)
            if why:
                raise StepFailed(f'{step}: apply would refuse the swarm spec: {why}')
            step = 'install'
            install_tree('delegate-cron')
            for command, step in (('check', 'delegate-cron check (first)'), ('validate', 'delegate-cron validate')):
                out(f'fleet-sign: {step} (before any touch) ...')
                run(step, [str(home / '.local/bin/delegate-cron'), command], log, env, cwd=root, out=out)
            touches = 0
            for step, argv, interactive in (
                    ('delegate-cron sign (touch the key)',
                     ['delegate-cron', 'sign', '--key', str(private), '--expect-sha256', sha(staged['delegate-cron']['catalog.yml'])], True),
                    ('delegate-cron verify', ['delegate-cron', 'verify'], False),
                    ('agent-swarm sign (touch the key)',
                     ['agent-swarm', 'sign', '--key', str(private), '--expect-sha256', digests['swarm']], True),
                    ('agent-swarm verify', ['agent-swarm', 'verify'], False),
                    ('agent-swarm apply', ['agent-swarm', 'apply'], False),
                    # an apply that sees the verified catalog removes the lapse burner (only then does the scheduler own the runs)
                    ('apply delegate_cron again', [make, 'apply', 'CHUNK=delegate_cron', 'NOKEY=1', 'NOSUDO=1'], False),
                    ('delegate-cron check', ['delegate-cron', 'check'], False)):
                if argv[0] in ('delegate-cron', 'agent-swarm'):
                    argv = [str(home / '.local/bin' / argv[0]), *argv[1:]]  # the installed tool, not whatever PATH finds first
                if interactive:
                    touches += 1
                    out(f'fleet-sign: >>> TOUCH NEEDED ({touches} of 2): {step}. Watch the YubiKey; touch it when it blinks. <<<')
                    sign_step(step, argv, log, env, root, out, ask, lambda: verify_installed(home, staged),
                              lambda cron=step.startswith('delegate-cron'): ready_to_sign(home, staged, keygen, cron, root), touches)
                else:
                    out(f'fleet-sign: {step}' + (' (no touch left: you can go) ...' if step.startswith('apply') else ' ...'))
                    run(step, argv, log, env, cwd=root, out=out)
                if step == 'delegate-cron verify':
                    cron_live = True
                    scheduler.close()
                swarm_live = swarm_live or step == 'agent-swarm apply'
            step = 'final check'
            verify_installed(home, staged)
            step = 'final verification'
            for tool, expected in (('delegate-cron', 'ok signed catalog sha256 ' + sha(staged['delegate-cron']['catalog.yml'])),
                                   ('agent-swarm', 'ok signature digest=' + digests['swarm'])):
                lines = run(step, [str(home / '.local/bin' / tool), 'verify'], log, env, cwd=root, out=out)
                if expected not in lines:
                    raise StepFailed(f'{tool} did not verify the confirmed digest')
            if agents_tool.applied_digest(home) != digests['swarm']:
                raise StepFailed('the verified swarm snapshot is not current')
    except (Refusal, agents_tool.Refusal, StepFailed, KeyboardInterrupt, OSError) as err:  # OSError: such as a full disk under the log
        interrupted = isinstance(err, KeyboardInterrupt)
        removed, kept = [], []
        # a signature over files that are not the shown ones must not stay; only the failing tree's own signature goes (a ctrl-c
        # or an OSError during a touch may leave one that no verify has checked: it goes too)
        bad = err.names if isinstance(err, TreeChanged) else [n for t, n in (('delegate-cron', 'delegate-cron'), ('agent-swarm', 'swarm'))
                                                              if step.startswith(t) and ('verify' in step
                                                                                         or (not isinstance(err, StepFailed) and 'sign' in step))]
        for tree, (files, signature) in previous.items():
            if (cron_live if tree == 'delegate-cron' else swarm_live):
                continue
            try:
                current = installed_tree(home, tree)
                if current != files:
                    # only what this run added goes: a file someone else put there meanwhile was never shown, so it stays
                    added = {rel for rel in current.keys() - files.keys() if staged[tree].get(rel) == current[rel]}
                    try:
                        install(home, {tree: files}, {tree: added})
                    except StepFailed as differs:  # such as that file: the old files are back, so their signature still goes on
                        out(f'fleet-sign: restored {tree}, with a difference left in place: {safe(differs)}')
                path = installed_path(home, tree) / SIGS[tree]
                if not path.exists() or read_regular(path) != signature:
                    atomic_write(path, signature, 0o600)
            except (OSError, Refusal, StepFailed) as restore:
                out(f'fleet-sign: could not restore {tree}: {safe(restore)}')
        for tree in bad:
            if tree in previous:
                continue
            try:
                os.unlink(installed_path(home, tree) / SIGS[tree])
                removed.append(f'{tree}/{SIGS[tree]}')
            except FileNotFoundError:
                pass
            except OSError as why:
                kept.append(f'{tree}/{SIGS[tree]} ({safe(why.strerror or why)})')
        scheduler.close()
        note = f'; removed {", ".join(removed)}' if removed else ''
        if kept:
            note += f'; COULD NOT REMOVE {", ".join(kept)}, a signature that is not to be trusted: remove it by hand'
        partial = cron_live and not swarm_live and 'delegate-cron' not in bad
        if partial:
            note += ('; PARTIAL: the delegate-cron catalog is signed and verified (its scheduler can now run tasks) but the swarm is NOT '
                     'confirmed applied (check `agent-swarm status`), so no standing agents are confirmed from this run; fix the cause and '
                     'run it again (the catalog stays as signed)')
        if partial or any(name.startswith('delegate-cron/') for name in kept):  # a catalog signature that stayed is live too
            burner, interrupted = burner_note(interrupted, lambda: remove_burner(make, logpath, env, root, out))
            note += burner
        if not cron_live or 'delegate-cron' in bad:
            note += scheduler_note(home, env)
        done = cron_live and swarm_live and not bad and step != 'final verification'
        if done:
            note += ('; both signatures are in place and applied, so no touch is left: after the fix an agent can finish with '
                     '`make apply CHUNK=delegate_cron NOKEY=1 NOSUDO=1` and `delegate-cron check`')
        why = 'interrupted (ctrl-c)' if isinstance(err, KeyboardInterrupt) else safe(err)
        out(f'fleet-sign: FAILED at {step}: {why}{note}; {log_note}config.yml is already updated'
            + ('' if done else ', run again after fixing it'))
        return 130 if interrupted else 1
    catalog_sha, swarm_sha = sha(staged['delegate-cron']['catalog.yml']), digests['swarm']
    swarm_file = sha(staged['swarm'][DIRS['swarm']])
    out(f'fleet-sign: OK {socket_name()}: delegate-cron and swarm signed and verified (catalog sha256 {catalog_sha[:12]}, swarm signing digest '
        f'{swarm_sha[:12]}; the swarm.yml file alone is {swarm_file[:12]} and is not what was signed)')
    out('fleet-sign: next, read-only: ' + post_sign_line(catalog_sha, swarm_sha))
    return 0


def socket_name():
    return os.uname().nodename.split('.')[0]


if __name__ == '__main__':
    sys.pycache_prefix = '/dev/null/none'  # nor any cached byte code of a later import (PyYAML in .venv)
    sys.exit(main())
