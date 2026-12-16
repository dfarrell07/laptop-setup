#!/usr/bin/env python3
"""make fleet-sign KEY=~/.ssh/id_ed25519_sk.pub: the owner's one command per machine for the scheduler and the agent set.

Agents stage the unsigned delegate-cron catalog and the agent-swarm spec in ~/.local/state/fleet-staging/{delegate-cron,swarm}/
(they may not write under ~/.config/laptop-setup). This command, run by the owner on a terminal:
  1. reads the staged files ONCE into memory and prints them: the catalog and the spec in full, the swarm prompts in full, every
     file's full sha256, the files it would remove, the key and the config.yml lines it will set; the owner reads this, types
     `yes`, and nothing else is trusted (staging is writable by any process of the same user: what is printed is exactly what is
     installed and signed, and the installed tree is compared with it before and after each signature);
  2. sets delegate_cron_enabled, agent_swarm_enabled and the key in agent_swarm_allowed_signers in config.yml, then applies the
     chunks agents, agents_swarm and delegate_cron with NOKEY=1 NOSUDO=1;
  3. installs the bytes it printed into ~/.config/laptop-setup/{delegate-cron,swarm}/ (0700 folders, 0600 files) and removes any
     other file under prompts/ there, so each tree equals staging;
  4. `delegate-cron validate`, `sign`, `verify`, then the delegate_cron apply again (it removes the lapse burner once it sees a
     verified catalog), `check`, then `agent-swarm validate`, `sign`, `apply`: two touches, back to back;
  5. prints one result line.
Run it again after any staged edit (a re-run raises the catalog's generation past the installed one). Exit status: 0 done, 1 a
step failed (the line says which; the log has the output; config.yml is already updated then, and a re-run is safe), 2 usage or a
refusal before anything changed. It needs no root, and the key's touch is the only secret step. Python standard library only.
"""
import argparse
from datetime import datetime, timedelta
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

DIRS = {'delegate-cron': 'catalog.yml', 'swarm': 'swarm.yml'}
CHUNKS = ('agents', 'agents_swarm', 'delegate_cron')
# the roles' own pattern (roles/claude/tasks/delegate_cron.yml, agent_swarm.yml), and no character that could break a YAML string
SIGNER_RE = re.compile(r'^sk-ssh-ed25519@openssh\.com AAAA[A-Za-z0-9+/]+={0,3}(?: [ -~]{1,100})?\Z')
UNSAFE_COMMENT = re.compile(r'''["'\\{}%#]''')
NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]*$')
PLACEHOLDER_RE = re.compile(rb'@[A-Za-z][A-Za-z0-9_]+@')
DIR_OVERRIDES = ('delegate_cron_dir', 'agent_swarm_dir', 'agent_fleet_dir')
GENERATION_RE = re.compile(rb'^generation:[ \t]*(\d+)', re.M)
MAX_FILES = 500
MAX_DEPTH = 3  # prompts/elastic/sub: folders below the main file's directory
MAX_BYTES = 1 << 20
ROOT = Path(__file__).resolve().parent.parent


class Refusal(Exception):
    """Something is wrong before any change: exit 2."""


class StepFailed(Exception):
    """A step ran and failed: exit 1."""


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


def read_regular(path):
    """The bytes of a regular file opened without following a symbolic link, at most MAX_BYTES."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as err:
        raise Refusal(f'cannot open {path}: {err}') from None
    with os.fdopen(fd, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise Refusal(f'{path} is not a regular file')
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise Refusal(f'{path} is too large')
    return data


def read_staged(home):
    """{'delegate-cron': {'catalog.yml': bytes, 'prompts/x': bytes}, 'swarm': {...}}, each read once."""
    base = home / '.local/state/fleet-staging'
    staged = {}
    for name, main_file in DIRS.items():
        folder = base / name
        plain_dir(folder, 'staging folder')
        files = {}
        for path in sorted(folder.rglob('*')):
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
            raise Refusal(f'{folder / main_file} is missing: nothing is staged for {name}')
        staged[name] = files
    return staged


def fill_live_proof(staged, now):
    """Fill @LIVE_PROOF@ in the staged catalog, if it has one, with a cron time 40 minutes from now ("M H d m *"), in memory, so
    what is shown and hashed is what is signed. Each machine has its own catalog and fills its own; returns the cron or None."""
    when = now + timedelta(minutes=40)
    cron = f'{when.minute} {when.hour} {when.day} {when.month} *'
    catalog = staged['delegate-cron']['catalog.yml']
    if b'@LIVE_PROOF@' not in catalog:
        return None
    staged['delegate-cron']['catalog.yml'] = catalog.replace(b'@LIVE_PROOF@', cron.encode())
    return cron


def check_placeholders(staged):
    for name, files in staged.items():
        for rel, data in files.items():
            found = PLACEHOLDER_RE.search(data)
            if found:
                raise Refusal(f'{name}/{rel} still holds the placeholder {found.group().decode()} (only @LIVE_PROOF@ is '
                              'filled here; the stager fills any other)')


def sha(data):
    return hashlib.sha256(data).hexdigest()


def installed_path(home, name):
    return home / '.config/laptop-setup' / name


def installed_main(home, name):
    try:
        return (installed_path(home, name) / DIRS[name]).read_bytes()
    except OSError:
        return None


def bump_generation(home, staged):
    """A re-run changes the catalog (the live-proof time) but not its generation, which the scheduler then refuses: raise the
    staged generation past the installed one, in memory, so what is shown and signed carries it. Returns a note or None."""
    old = installed_main(home, 'delegate-cron')
    catalog = staged['delegate-cron']['catalog.yml']
    if old is None or old == catalog:
        return None
    before, now_ = GENERATION_RE.search(old), GENERATION_RE.search(catalog)
    if not before or not now_ or int(now_.group(1)) > int(before.group(1)):
        return None
    new = int(before.group(1)) + 1
    staged['delegate-cron']['catalog.yml'] = GENERATION_RE.sub(f'generation: {new}'.encode(), catalog, count=1)
    return f'generation raised from {now_.group(1).decode()} to {new}: the installed catalog was generation {before.group(1).decode()}'


def installed_tree(home, name):
    """{rel: bytes} of the main file and everything under prompts/ that is installed now; a symbolic link is an error."""
    folder = installed_path(home, name)
    found = {}
    for rel in (DIRS[name],):
        path = folder / rel
        if path.is_symlink():
            raise StepFailed(f'{path} is a symbolic link')
        if path.is_file():
            found[rel] = path.read_bytes()
    prompts = folder / 'prompts'
    if prompts.is_symlink():
        raise StepFailed(f'{prompts} is a symbolic link')
    if prompts.is_dir():
        for path in sorted(prompts.rglob('*')):
            if path.is_symlink():
                raise StepFailed(f'{path} is a symbolic link')
            if path.is_file():
                found[path.relative_to(folder).as_posix()] = path.read_bytes()
    return found


def stale_files(home, staged):
    """Installed prompt files that staging does not hold: they would be signed unseen, so install removes them."""
    out = {}
    for name, files in staged.items():
        try:
            out[name] = sorted(rel for rel in installed_tree(home, name) if rel not in files)
        except (StepFailed, OSError):
            out[name] = []
    return out


def esc(data):
    """Printable text: anything a terminal could act on (escape sequences, carriage returns) is shown as \\xNN."""
    text = data.decode('utf-8', errors='replace')
    return ''.join(ch if ch in '\n\t' or (ch.isprintable() and ch != '�') else f'\\x{ord(ch):02x}' for ch in text)


def show(home, staged, signer, fingerprint, stale, notes, out):
    out(f'Key to trust and sign with: {fingerprint}')
    out(f'  comment: {" ".join(signer.split()[2:]) or "(none)"}')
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
            out(f'  REMOVE   {rel} (installed, not staged)')
        full = [DIRS[name]] + ([rel for rel in files if rel != DIRS[name]] if name == 'swarm' else [])
        for rel in full:
            out(f'\n--- {name}/{rel} ---\n{esc(files[rel]).rstrip()}\n--- end {rel} ---')
        if name == 'delegate-cron':
            out('\nPrompt files (each is pinned by its sha256 in the catalog above; `delegate-cron validate` checks it): first line')
            for rel, data in files.items():
                if rel != DIRS[name]:
                    first = esc(data).strip().split('\n', 1)[0][:100]
                    out(f'  {rel}: {first}')
    out('\nconfig.yml: delegate_cron_enabled: true, agent_swarm_enabled: true, and this key in agent_swarm_allowed_signers')
    out(f'Then: make apply CHUNK={", ".join(CHUNKS)} (NOKEY=1 NOSUDO=1), install exactly the above, validate, and two touches.')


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
    lines[i] = 'agent_swarm_allowed_signers:' + ('\n' if not lines[i].split(':', 1)[1].strip().startswith('#') else
                                                 ' ' + lines[i].split(':', 1)[1].strip() + '\n')
    lines.insert(last + 1, item)
    return ''.join(lines)


def read_config(config):
    if config.is_symlink() or not config.is_file():
        raise Refusal(f'{config} is missing or is a symbolic link')
    text = config.read_text()
    for key in DIR_OVERRIDES:
        if re.search(rf'^\s*{key}\s*:', text, re.M):
            raise Refusal(f'config.yml sets {key}: the tools would sign a folder other than the one this installs into; '
                          'remove it or install by hand')
    return text


def atomic_write(target, data, mode):
    """Write next to target under a fresh random name (mode 0600 from the start), then rename over it."""
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name + '.fleet-sign.')
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_config(config, text, signer):
    new = add_signer(set_bool(set_bool(text, 'delegate_cron_enabled'), 'agent_swarm_enabled'), signer)
    if new != text:
        atomic_write(config, new.encode(), config.stat().st_mode & 0o777)


def install(home, staged):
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
            for rel in installed_tree(home, name):  # whatever else is under prompts/ would be signed unseen
                if rel not in files:
                    (folder / rel).unlink()
    except OSError as err:
        raise StepFailed(f'install: {err}') from None
    verify_installed(home, staged)


def verify_installed(home, staged):
    """The installed trees are exactly what the owner was shown."""
    try:
        for name, files in staged.items():
            if installed_tree(home, name) != files:
                raise StepFailed(f'the installed {name} files differ from what was shown (changed by another process?): run again')
    except OSError as err:
        raise StepFailed(f'cannot read the installed files: {err}') from None


def run(step, argv, log, env, cwd=None, interactive=False):
    log.write(f'\n== {step}: {" ".join(argv)}\n')
    log.flush()
    try:
        if interactive:  # the touch prompt and what the signer prints (generation, digest) go to the terminal
            result = subprocess.run(argv, env=env, cwd=cwd, stdin=None, stdout=None, stderr=None, check=False)
        else:
            result = subprocess.run(argv, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                    check=False)
    except OSError as err:
        raise StepFailed(f'{step}: {err}') from None
    if result.returncode != 0:
        raise StepFailed(f'{step} exited {result.returncode}')


def main(argv=None, tty=None, ask=input, out=print, home=None, root=None, make='make', now=None):
    parser = argparse.ArgumentParser(prog='fleet-sign', description=__doc__.splitlines()[0])
    parser.add_argument('--key', required=True, help='the touch key public file (id_..._sk.pub) next to its handle')
    args = parser.parse_args(argv)
    home = home or Path.home()
    root = root or ROOT
    if os.geteuid() == 0:
        out('fleet-sign: run it as yourself, not root')
        return 2
    tty = (sys.stdin.isatty() and sys.stdout.isatty()) if tty is None else tty
    if not tty:
        out('fleet-sign: needs a terminal: the owner reads what is printed and types yes')
        return 2
    try:
        signer, private = read_key(args.key)
        config_text = read_config(root / 'config.yml')
        add_signer(set_bool(set_bool(config_text, 'delegate_cron_enabled'), 'agent_swarm_enabled'), signer)  # refuse early
        staged = read_staged(home)
        notes = []
        cron = fill_live_proof(staged, now or datetime.now())
        if cron:
            notes.append(f'@LIVE_PROOF@ in the catalog becomes the cron time "{cron}" (40 minutes from now, local time)')
        bumped = bump_generation(home, staged)
        if bumped:
            notes.append(bumped)
        check_placeholders(staged)
        result = subprocess.run(['ssh-keygen', '-lf', str(private.with_name(private.name + '.pub'))], capture_output=True,
                                text=True, check=False)
        if result.returncode != 0 or not result.stdout.strip():
            raise Refusal('ssh-keygen -l cannot read the public key')
        show(home, staged, signer, result.stdout.strip(), stale_files(home, staged), notes, out)
        try:
            answer = ask('Type yes to install and sign exactly what is printed above: ').strip()
        except EOFError:
            answer = ''
        if answer != 'yes':
            out('fleet-sign: nothing changed')
            return 2
        write_config(root / 'config.yml', config_text, signer)
    except Refusal as err:
        out(f'fleet-sign: refused, nothing changed: {err}')
        return 2
    except OSError as err:
        out(f'fleet-sign: nothing changed: {err}')
        return 2
    logdir = home / '.cache/laptop-setup/logs'
    logdir.mkdir(parents=True, exist_ok=True)
    logpath = logdir / 'fleet-sign-latest.log'
    env = {**os.environ, 'PATH': f'{home}/.local/bin:{os.environ.get("PATH", "")}', 'SSH_ASKPASS_REQUIRE': 'never'}
    step = 'start'
    try:
        with open(logpath, 'w') as log:
            for chunk in CHUNKS:
                step = f'apply {chunk}'
                out(f'fleet-sign: {step} (no sudo, no touch) ...')
                run(step, [make, 'apply', f'CHUNK={chunk}', 'NOKEY=1', 'NOSUDO=1'], log, env, cwd=root)
            step = 'install'
            install(home, staged)
            for step, argv, interactive in (
                    ('delegate-cron validate', ['delegate-cron', 'validate'], False),
                    ('delegate-cron sign (touch the key)', ['delegate-cron', 'sign', '--key', str(private)], True),
                    ('delegate-cron verify', ['delegate-cron', 'verify'], False),
                    # an apply that sees the verified catalog removes the lapse burner (only then does the scheduler own the runs)
                    ('apply delegate_cron again', [make, 'apply', 'CHUNK=delegate_cron', 'NOKEY=1', 'NOSUDO=1'], False),
                    ('delegate-cron check', ['delegate-cron', 'check'], False),
                    ('agent-swarm validate', ['agent-swarm', 'validate'], False),
                    ('agent-swarm sign (touch the key)', ['agent-swarm', 'sign', '--key', str(private)], True),
                    ('agent-swarm apply', ['agent-swarm', 'apply'], False)):
                if 'sign' in step:
                    verify_installed(home, staged)  # nothing changed since the owner's yes, just before the touch
                out(f'fleet-sign: {step} ...')
                run(step, argv, log, env, cwd=root, interactive=interactive)
                if 'sign' in step:
                    verify_installed(home, staged)  # nor while it was signed: a changed tree means do not trust the signature
            step = 'final check'
            verify_installed(home, staged)
    except StepFailed as err:
        out(f'fleet-sign: FAILED at {step}: {err}; output in {logpath}; config.yml is already updated, run again after fixing it')
        return 1
    digests = ', '.join(f'{name} {sha(files[main])[:12]}' for (name, files), main in zip(staged.items(), DIRS.values()))
    out(f'fleet-sign: OK {socket_name()}: delegate-cron and swarm signed and verified ({digests}); delegate-cron status shows tasks')
    return 0


def socket_name():
    return os.uname().nodename.split('.')[0]


if __name__ == '__main__':
    sys.exit(main())
