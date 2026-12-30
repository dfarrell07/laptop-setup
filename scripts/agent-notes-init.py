#!/usr/bin/env python3
"""The machine half of make agent-notes-init (docs/agent-notes-setup.md). The same command on every machine, safe to repeat.

  agent-notes-init.py precheck   before any touch: the tools, the deployed agent-notes and github.com's host key
  agent-notes-init.py apply      the vault's store entry as JSON on stdin (scripts/vault-set-agent-notes.py prints it once it
                                 is in the shared vault): bring the private GitHub repository in step, write this machine's
                                 files, make the checkout, sync and check
  agent-notes-init.py check      exit 0 when the store is set up here (also the owner-todo probe)

Nothing secret is printed. Every file is written through a temporary file and a rename, mode 600, in a directory of mode 700;
a link where a file belongs is refused. Exit status: 0 done, 1 refused or not set up (the message says why), 2 usage.
"""
import base64
import fcntl
import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOL_SOURCE = ROOT / 'roles/claude/files/agent-notes.py'
MACHINE_RE = re.compile(r'[a-z0-9]{1,16}')
PUBLIC_RE = re.compile(r'ssh-ed25519 [A-Za-z0-9+/]{40,}={0,2}')
FIELDS = {
    'repo': re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}/(?!\.{1,2}$)[A-Za-z0-9._-]{1,100}'),
    'repo_id': re.compile(r'[a-z0-9]{16,64}'),
    'age_recipient': re.compile(r'age1[a-z0-9]{20,}'),
    'identity': re.compile(r'AGE-SECRET-KEY-1[A-Z0-9]{20,}'),
    'signer': re.compile(r'[A-Za-z0-9+/]{100,4000}={0,2}'),        # the OpenSSH private key file, base64
    'signer_pub': PUBLIC_RE,
    'deploy_key': re.compile(r'[A-Za-z0-9+/]{100,4000}={0,2}'),
    'deploy_pub': PUBLIC_RE,
}
AREAS = ('review', 'handoff', 'machine', 'runs', 'journal', 'project', 'steps', 'facts', 'memory')   # fixed for the life of a store: sync refuses a change
STORE_CAP = 262144
FILES = ('machine', 'identity.age', 'signer_ed25519', 'deploy_key', 'allowed_signers', 'pins.yml', 'store.yml')
RULESET = 'agent-notes main'
TIMER = 'agent-notes-sync.timer'
AGENT_LABEL = 'com.laptop-setup.agent-notes-sync'


def die(message):
    print(f'ERROR: {message}', file=sys.stderr)
    sys.exit(1)


def warn(message):
    print(f'WARN:  {message}', file=sys.stderr)


def home():
    return Path(os.environ.get('HOME') or str(Path.home()))


def load_tool():
    """The checkout's agent-notes as a module: its paths, git environment and store.yml reader, so there is one of each."""
    loader = SourceFileLoader('agent_notes', str(TOOL_SOURCE))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def run(argv, input=None, env=None, timeout=60):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                          env=env or {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(home()), 'LC_ALL': 'C'},
                          start_new_session=True,  # no controlling terminal: nothing can prompt
                          **({'input': input} if input is not None else {'stdin': subprocess.DEVNULL}))


def need(tool):
    if not shutil.which(tool):
        die(f'{tool} is not installed here: make packages first; nothing changed')


def plain(path):
    """A regular file that is not a link, or absent."""
    if os.path.lexists(path) and (os.path.islink(path) or not os.path.isfile(path)):
        die(f'{path} is a link or not a regular file: move it away first')


def ensure_dir(path):
    path = Path(path)
    if path.is_symlink():
        die(f'{path} is a link: move it away first')
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.stat().st_mode & 0o777 != 0o700:
        path.chmod(0o700)


def write_private(path, text):
    """Replace path with text atomically (mode 600), unless it already holds exactly that. Returns whether it changed."""
    path = Path(path)
    plain(path)
    if path.exists() and path.read_text() == text and path.stat().st_mode & 0o777 == 0o600:
        return False
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.agent-notes-init.')
    try:
        with os.fdopen(fd, 'w') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        raise
    return True


def recipient_of(secret):
    """The recipient an identity belongs to (age-keygen -y reads the key from stdin, so it never touches a file)."""
    need('age-keygen')
    result = run(['age-keygen', '-y'], input=secret + '\n')
    line = result.stdout.strip()
    return line if result.returncode == 0 and FIELDS['age_recipient'].fullmatch(line) else ''


def check_entry(entry):
    """The vault's vault_agent_notes, validated; dies naming the field (never its value)."""
    fix = 'fix it with make vault-edit (docs/agent-notes-setup.md)'
    if not isinstance(entry, dict):
        die(f'vault_agent_notes in the vault is not a mapping: {fix}')
    for field, regex in FIELDS.items():
        if not isinstance(entry.get(field), str) or not regex.fullmatch(entry[field]):
            die(f'vault_agent_notes.{field} in the vault is missing or malformed: {fix}')
    if set(entry) - set(FIELDS):
        die(f'vault_agent_notes in the vault has a field this version does not know: {fix}')
    if recipient_of(entry['identity']) != entry['age_recipient']:
        die(f'vault_agent_notes.age_recipient is not the recipient of vault_agent_notes.identity: {fix}')
    need('ssh-keygen')
    with tempfile.TemporaryDirectory(prefix='agent-notes-keys-') as directory:
        path = Path(directory) / 'key'
        for private, public in (('signer', 'signer_pub'), ('deploy_key', 'deploy_pub')):
            write_private(path, private_key(entry, private))
            derived = run(['ssh-keygen', '-y', '-P', '', '-f', str(path)])
            if derived.returncode or derived.stdout.split()[:2] != entry[public].split():
                die(f'vault_agent_notes.{private} must be an unencrypted Ed25519 key matching vault_agent_notes.{public}: {fix}')
    return entry


def private_key(entry, field):
    try:
        text = base64.b64decode(entry[field]).decode('ascii', errors='replace')
    except ValueError:   # binascii.Error: a value that fits the pattern but is not base64
        text = ''
    if not text.startswith('-----BEGIN OPENSSH PRIVATE KEY-----\n'):
        die(f'vault_agent_notes.{field} in the vault is not an OpenSSH private key: fix it with make vault-edit')
    return text


def store_text(entry):
    """The one store.yml of this store: written to a new repository and required of an existing one."""
    return (f"version: 1\nrepo_id: {entry['repo_id']}\nage_recipient: {entry['age_recipient']}\n"
            f"areas: [{', '.join(AREAS)}]\nmax_entry_bytes: {STORE_CAP}\n")


def machine_id(config):
    """This machine's existing id, if present."""
    path = config / 'machine'
    plain(path)
    have = path.read_text(errors='replace').strip() if path.exists() else ''
    if have and not MACHINE_RE.fullmatch(have):
        die(f'{path} does not hold a machine id (1-16 of a-z0-9): restore the id, or remove the file to recover it from the spool')
    return have


def recover_machine_id(notes, p, entry):
    """The only verified spool author, or a new id when the spool has no notes."""
    author = None
    try:
        with tempfile.TemporaryDirectory(prefix='agent-notes-recovery-') as directory:
            config = Path(directory)
            (config / 'allowed_signers').write_text(f'store namespaces="agent-notes" {entry["signer_pub"]}\n')
            for area in AREAS:
                for path in notes.entry_files(p['spool'], area, strict=True):
                    rel = path.relative_to(p['spool']).as_posix()
                    name = notes.NAME.fullmatch(path.name)
                    blob = notes.read_file(path, STORE_CAP)
                    parsed = notes.parse_note(blob) if blob is not None and len(blob) <= STORE_CAP else None
                    if not parsed:
                        raise notes.Broken(f'{rel} is unreadable or malformed')
                    header, raw, sig, ciphertext = parsed
                    mid = name.group(1)
                    if (header['author'] != mid or header['area'] != area or header['counter'] != int(name.group(2))
                            or not notes.verify({'config': config}, sig, notes.signed_bytes(entry['repo_id'], rel, raw, ciphertext),
                                                cached=False, strict=True)):
                        raise notes.Broken(f'{rel} does not verify for this store')
                    if author is not None and author != mid:
                        raise notes.Broken('the spool has more than one verified author')
                    author = mid
    except (notes.Broken, OSError) as e:
        die(f'machine id recovery required: {e}. Restore the machine file before retrying')
    return author or 'm' + secrets.token_hex(4)


def write_files(entry, mid):
    """This machine's files in ~/.config/agent-notes, from the vault's values. Returns the names that changed."""
    config = home() / '.config/agent-notes'
    files = {
        'machine': mid + '\n',
        'identity.age': '# the agent-notes age identity, shared by every machine (docs/agent-notes-setup.md)\n'
                        f"# public key: {entry['age_recipient']}\n{entry['identity']}\n",
        'signer_ed25519': private_key(entry, 'signer'),
        'deploy_key': private_key(entry, 'deploy_key'),
        'allowed_signers': f'store namespaces="agent-notes" {entry["signer_pub"]}\n',
        'pins.yml': f"repo_id: {entry['repo_id']}\nage_recipient: {entry['age_recipient']}\n",
        'store.yml': store_text(entry),
    }
    return [name for name in FILES if write_private(config / name, files[name])]


def archive_other_store(notes, p, entry):
    """A new repo_id (the store was replaced): move the old checkout and state aside, so nothing of it reaches the new one.
    The old id is the pinned one, or the checkout's when the configuration was removed."""
    pins = p['config'] / 'pins.yml'
    plain(pins)
    held = pins if pins.exists() else p['repo'] / 'store.yml'
    plain(held)
    if not held.exists():
        return
    old = str(notes.parse_store(notes.read_small(held)).get('repo_id', ''))
    if old == entry['repo_id']:
        return
    suffix = '.old-' + time.strftime('%Y%m%d-%H%M%S')
    p['state'].mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(p['state'] / 'sync.lock', 'a') as sync, open(p['state'] / 'lock', 'a') as append:
        fcntl.flock(sync, fcntl.LOCK_EX)        # a sync or an append that is running finishes first
        fcntl.flock(append, fcntl.LOCK_EX)
        (p['config'] / 'store.yml').unlink(missing_ok=True)     # an append that waited finds no store (written anew below)
        for path in (p['repo'], p['state']):
            if os.path.lexists(path):
                os.rename(path, path.with_name(path.name + suffix))
                warn(f'the store was replaced: kept the old {path} as {path.name}{suffix} (its unsent notes too)')


def gh(*args, input=None):
    env = dict(os.environ, GH_PROMPT_DISABLED='1', GH_HOST='github.com', NO_COLOR='1')
    return run(['gh', *args], input=input, env=env)


def gh_json(*args):
    result = gh(*args)
    if result.returncode:
        return None
    try:
        return json.loads(result.stdout)
    except ValueError:
        return None


def require_private_repo(repo, info):
    if not isinstance(info, dict) or info.get('private') is not True or info.get('fork') is not False:
        die(f'{repo} exists and is not a private repository of its own: notes are not sent there. Choose another name with '
            'make vault-edit (vault_agent_notes.repo)')


def reconcile_github(entry):
    """Make the private repository and its deploy key match the entry. A machine whose gh cannot administer the repository
    skips this with a warning (another machine did it, or the clone below says what is missing). A repository that exists
    and is not the owner's private one is refused: notes never go there."""
    repo = entry['repo']
    if not shutil.which('gh'):
        warn(f'gh is not installed: {repo} and its deploy key are not checked')
        return
    result = gh('api', f'repos/{repo}')
    if result.returncode:
        if 'HTTP 404' not in result.stderr:
            warn(f'gh could not read {repo}: its visibility and deploy key are not checked (gh auth status)')
            return
        made = gh('repo', 'create', repo, '--private', '--disable-issues', '--disable-wiki',
                  '--description', 'Signed, encrypted notes between machines (agent-notes)')
        if not made.returncode:
            print(f'OK:    created the private repository {repo}', file=sys.stderr)
        result = gh('api', f'repos/{repo}')     # read even after a failed create: another machine may have made it
        if result.returncode:   # also how a gh login that cannot see the repository looks: the fetch below decides
            warn(f'could not create or read the private repository {repo}: {made.stderr.strip()[:200]} (gh auth status)')
            return
    info = json.loads(result.stdout)
    require_private_repo(repo, info)
    if not (info.get('permissions') or {}).get('admin'):
        warn(f'this gh login cannot administer {repo}: its deploy key is not checked')
        return
    require_this_store(entry)                   # before the repository gets a key that can write to it

    def registered():
        keys = gh_json('api', f'repos/{repo}/keys?per_page=100')
        return None if keys is None else [k for k in keys if k.get('key', '').split()[:2] == entry['deploy_pub'].split()]

    mine = registered()
    if mine is None:
        warn(f'gh could not list the deploy keys of {repo}: not checked')
        return
    if mine and mine[0].get('read_only'):
        die(f'the deploy key on {repo} is read-only: delete it (gh repo deploy-key list -R {repo}) and run this again')
    if not mine:
        added = gh('api', '-X', 'POST', f'repos/{repo}/keys', '-f', 'title=agent-notes', '-f', f"key={entry['deploy_pub']}",
                   '-F', 'read_only=false')
        if added.returncode and not any(not k.get('read_only') for k in registered() or []):   # or another machine did it
            die(f'could not add the deploy key to {repo}: {added.stderr.strip()[:200]}')
        print(f'OK:    registered the deploy key on {repo}', file=sys.stderr)
    protect_main(repo)


def other_store(repo):
    return (f"{repo} holds other data than this store (another store, or changed by hand): nothing was synced. For a new "
            'store remove vault_agent_notes with make vault-edit, then make agent-notes-init REPO=owner/new-name '
            '(docs/agent-notes-setup.md)')


def require_this_store(entry):
    """The repository is empty, or its main holds this store's store.yml."""
    repo = entry['repo']
    branches = gh_json('api', f'repos/{repo}/branches?per_page=1')
    if branches is None:
        die(f'gh could not list the branches of {repo}: run this again')
    if not branches:
        return
    have = gh('api', f'repos/{repo}/contents/store.yml?ref=main', '-H', 'Accept: application/vnd.github.raw+json')
    if have.returncode and 'HTTP 404' not in have.stderr:
        die(f'gh could not read store.yml in {repo}: run this again')
    if have.returncode or have.stdout != store_text(entry):
        die(other_store(repo))


def protect_main(repo):
    """Best effort: no force push or deletion of main (sync refuses a rollback whether or not GitHub enforces this)."""
    have = gh_json('api', f'repos/{repo}/rulesets')
    if have is not None and any(r.get('name') == RULESET for r in have):
        return
    body = {'name': RULESET, 'target': 'branch', 'enforcement': 'active',
            'conditions': {'ref_name': {'include': ['refs/heads/main'], 'exclude': []}},
            'rules': [{'type': 'deletion'}, {'type': 'non_fast_forward'}]}
    if gh('api', '-X', 'POST', f'repos/{repo}/rulesets', '--input', '-', input=json.dumps(body)).returncode:
        warn(f'GitHub did not take a ruleset for {repo} (not offered for this plan?); sync still refuses a rollback')


def remote_url(repo):
    return f'git@github.com:{repo}.git'


def checkout(notes, p, entry, mid):
    """The checkout, on main, holding exactly this store's store.yml; an empty repository is seeded with it."""
    repo, url = p['repo'], remote_url(entry['repo'])
    if repo.is_symlink():
        die(f'{repo} is a link: move it away first')
    if not (repo / '.git').exists():
        if repo.exists() and any(repo.iterdir()):
            die(f'{repo} exists and is not a git checkout: move it away first')
        repo.mkdir(mode=0o700, parents=True, exist_ok=True)
        notes.git(p, mid, 'init', '-q', '-b', 'main')

    def git(*args, ok=(0,)):
        return notes.git(p, mid, *args, ok=ok)

    code, out, _ = git('config', '--get', 'remote.origin.url', ok=(0, 1))
    if code:
        git('remote', 'add', 'origin', url)
    elif out.decode().strip() != url:
        die(f'{repo} is a checkout of another remote than {url}: move it away and run this again')
    wanted, refused = store_text(entry).encode(), None
    for _ in range(3):                                  # again when the push of the first commit is refused
        try:
            git('fetch', '-q', '--no-tags', 'origin')
        except (notes.Broken, notes.Offline) as e:
            die(f'cannot fetch {url} with the deploy key: {e}. Is the key registered (run this on a machine whose gh login '
                'owns the repository), and can this network reach github.com on port 22?')
        notes.write_health(p, 'ok')     # the key works: an earlier refusal must not delay the sync below
        code, out, _ = git('rev-parse', '-q', '--verify', 'refs/remotes/origin/main', ok=(0, 1))
        if code == 0:
            sha = out.decode().strip()
            break
        (repo / 'store.yml').write_bytes(wanted)
        git('add', '--', 'store.yml')
        code, _, _ = git('diff', '--cached', '--quiet', '--', 'store.yml', ok=(0, 1))
        if code:
            git('commit', '-q', '-s', '-m', 'store: agent-notes', '--', 'store.yml')
        try:
            git('push', '-q', 'origin', 'HEAD:refs/heads/main')
        except (notes.Broken, notes.Offline) as e:
            refused = e                                 # perhaps another machine's first commit got there: fetch again
    else:
        die(f'could not push the first commit to {url}: {refused}')
    code, have, _ = git('show', f'{sha}:store.yml', ok=(0, 128))
    if code or have != wanted:
        die(other_store(entry['repo']))
    code, _, _ = git('rev-parse', '-q', '--verify', 'HEAD', ok=(0, 1))
    if code == 0:
        code, _, _ = git('merge-base', 'HEAD', sha, ok=(0, 1))
        if code == 0:
            return                                      # the sync merges and pushes
        _, held, _ = git('ls-tree', '-r', '--name-only', 'HEAD')
        if held.decode().split() != ['store.yml']:      # not just our own first commit that never got out
            die(f'{repo} shares no history with {url}: move it away and run this again')
    _, empty, _ = git('hash-object', '-t', 'tree', '--stdin')
    notes.tree_changes_ok(p, {'areas': AREAS}, mid, empty.decode().strip(), sha, initial=True)
    git('reset', '-q', '--hard', sha)


def timer_loaded():
    if sys.platform == 'darwin':
        argv = ['launchctl', 'print', f'gui/{os.getuid()}/{AGENT_LABEL}']
    else:
        argv = ['systemctl', '--user', 'is-enabled', TIMER]
    env = dict(os.environ)       # systemctl --user needs the session's bus
    try:
        return run(argv, env=env).returncode == 0
    except OSError:
        return False


def tool_path():
    return home() / '.local/bin/agent-notes'


def precheck():
    for tool in ('git', 'ssh', 'ssh-keygen', 'age', 'age-keygen'):
        need(tool)
    deployed = tool_path()
    if not deployed.is_file() or deployed.read_bytes() != TOOL_SOURCE.read_bytes():
        die('agent-notes here is missing or differs from this checkout: make apply CHUNK=agents NOKEY=1 NOSUDO=1; '
            'nothing changed')
    config = home() / '.config/agent-notes'
    if config.parent.is_symlink() or config.is_symlink():
        die(f'{config} is a link or under one: move it away first; nothing changed')
    for name in FILES:
        plain(config / name)
    if run(['ssh-keygen', '-F', 'github.com', '-f', str(home() / '.ssh/known_hosts')]).returncode:
        die('github.com is not in ~/.ssh/known_hosts: make apply CHUNK=ssh_client; nothing changed')
    if not shutil.which('gh'):
        warn('gh is not installed: the GitHub repository must already exist with the deploy key')


def apply(entry):
    entry = check_entry(entry)
    notes = load_tool()
    p = notes.paths()
    precheck()
    p['config'].parent.mkdir(parents=True, exist_ok=True)
    ensure_dir(p['config'])
    mid = machine_id(p['config'])
    reconcile_github(entry)                             # first: a refused repository leaves the files alone
    archive_other_store(notes, p, entry)
    mid = mid or recover_machine_id(notes, p, entry)
    written = write_files(entry, mid)
    print(f"OK:    machine {mid}: wrote {', '.join(written) if written else 'no files (all current)'} (values not shown)",
          file=sys.stderr)
    p['state'].mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(p['state'] / 'sync.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)                # no timer sync while the checkout is being made
        try:
            checkout(notes, p, entry, mid)
        except (notes.Broken, notes.Offline, notes.SyncRefused) as e:
            die(f"the checkout {p['repo']} could not be prepared: {e}")
    for command in ('sync', 'check'):
        done = run([sys.executable, '-I', '-B', str(tool_path()), command], timeout=600)
        sys.stderr.write(done.stdout + done.stderr)
        if done.returncode:
            die(f'agent-notes {command} failed (exit {done.returncode})')
    if not timer_loaded():
        warn(f'the sync timer is not loaded: make apply CHUNK=agents NOKEY=1 NOSUDO=1 (notes still sync after each append)')
    print(f"OK:    agent-notes is set up here: {entry['repo']}", file=sys.stderr)


def check():
    """For owner-todo: set up means `agent-notes check` passes and there is a checkout to sync."""
    tool = tool_path()
    if not tool.is_file():
        print('agent-notes is not deployed here yet: make apply CHUNK=agents NOKEY=1 NOSUDO=1')
        return 1
    result = run([sys.executable, '-I', '-B', str(tool), 'check'], timeout=120)
    sys.stdout.write(result.stdout)
    sys.stderr.write(result.stderr)
    if result.returncode:
        return 1
    repo, config = home() / '.local/share/agent-notes/repo', home() / '.config/agent-notes'
    fetched = (repo / '.git').is_dir() and not run(
        ['git', f'--git-dir={repo}/.git', 'rev-parse', '-q', '--verify', 'refs/remotes/origin/main']).returncode
    if not fetched or not (repo / 'store.yml').is_file() or (repo / 'store.yml').read_bytes() != (config / 'store.yml').read_bytes():
        print('agent-notes has keys but no complete checkout yet')
        return 1
    return 0


def main(argv):
    command = argv[1] if len(argv) == 2 else ''
    if command == 'precheck':
        precheck()
        return 0
    if command == 'apply':
        try:
            entry = json.load(sys.stdin)
        except ValueError:
            die('no store entry on stdin; nothing changed')
        apply(entry)
        return 0
    if command == 'check':
        return check()
    print(__doc__.split('\n\n')[0], file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv))
