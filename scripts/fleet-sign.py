#!/usr/bin/env python3
"""make fleet-sign KEY=~/.ssh/id_ed25519_sk.pub: the owner's one command per machine for the scheduler and the agent set.

Agents stage the unsigned delegate-cron catalog and the agent-swarm spec in ~/.local/state/fleet-staging/{delegate-cron,swarm}/
(they may not write under ~/.config/laptop-setup). This command, run by the owner on a terminal:
  1. reads the staged files once and shows each with its sha256 and whether it is new, changed or the same as what is
     installed, with the key and the config.yml lines it will set; the owner reads this, types `yes`, and nothing else is trusted
     (staging is writable by any process of the same user: what he saw is exactly what is installed and signed);
  2. sets delegate_cron_enabled, agent_swarm_enabled and the key in agent_swarm_allowed_signers in config.yml, then applies the
     chunks agents, agents_swarm and delegate_cron with NOKEY=1 NOSUDO=1;
  3. installs the bytes it showed into ~/.config/laptop-setup/{delegate-cron,swarm}/ (0700 folders, 0600 files);
  4. `delegate-cron validate`, `sign`, `verify`, then the delegate_cron apply again (it removes the lapse burner once it sees a
     verified catalog), `check`, then `agent-swarm validate`, `sign`, `apply`: two touches, back to back;
  5. prints one result line.
Run it again after any staged edit. Exit status: 0 done, 1 a step failed (the line says which; the log has the output), 2 usage or
a refusal before anything changed. It needs no root, and the key's touch is the only secret step. Python standard library only.
"""
import argparse
from datetime import datetime, timedelta
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys

DIRS = {'delegate-cron': 'catalog.yml', 'swarm': 'swarm.yml'}
CHUNKS = ('agents', 'agents_swarm', 'delegate_cron')
SIGNER_RE = re.compile(r'^sk-ssh-ed25519@openssh\.com AAAA[A-Za-z0-9+/=]+(?: \S.*)?$')
NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]*$')
PLACEHOLDER_RE = re.compile(rb'@[A-Z][A-Z0-9_]{2,}@')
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
        raise Refusal(f'{pub} must hold exactly one sk-ssh-ed25519@openssh.com line (a touch key)')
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
            data = path.read_bytes()
            if len(data) > MAX_BYTES or len(files) >= MAX_FILES:
                raise Refusal(f'{path} is too large or there are too many files')
            files[rel.as_posix()] = data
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


def installed_state(home, name, rel, data):
    path = home / '.config/laptop-setup' / name / rel
    try:
        old = path.read_bytes()
    except OSError:
        return 'new'
    return 'same' if old == data else 'changed'


def show(home, staged, signer, fingerprint, out):
    out(f'Key to trust and sign with: {fingerprint}')
    out(f'  {signer.split()[0]} ... {" ".join(signer.split()[2:]) or "(no comment)"}')
    for name, files in staged.items():
        out(f'\nStaged {name} (installs into ~/.config/laptop-setup/{name}/):')
        for rel, data in files.items():
            out(f'  {installed_state(home, name, rel, data):8} {sha(data)[:16]}  {len(data):7} B  {rel}')
    out('\nconfig.yml: delegate_cron_enabled: true, agent_swarm_enabled: true, and this key in agent_swarm_allowed_signers')
    out(f'Then: make apply CHUNK={", ".join(CHUNKS)} (NOKEY=1 NOSUDO=1), validate, and two touches (delegate-cron sign, agent-swarm sign).')
    out('Read the files above (cat ~/.local/state/fleet-staging/...) before you type yes: whatever is shown is what gets signed.')


def set_bool(text, key):
    pattern = re.compile(rf'^{re.escape(key)}:.*$', re.M)
    if pattern.search(text):
        return pattern.sub(f'{key}: true', text, count=1)
    return text + ('' if text.endswith('\n') or not text else '\n') + f'{key}: true\n'


def add_signer(text, signer):
    """Add the key to agent_swarm_allowed_signers; refuse a form this cannot edit safely."""
    blob = signer.split()[1]
    lines = text.splitlines(keepends=True)
    item = f'  - "{signer}"\n'
    for i, line in enumerate(lines):
        if not line.startswith('agent_swarm_allowed_signers:'):
            continue
        value = line.split(':', 1)[1].strip()
        if value not in ('', '[]'):
            raise Refusal('agent_swarm_allowed_signers in config.yml is in a form this command does not edit: add the key by hand')
        j = i + 1
        while j < len(lines) and re.match(r'^\s+-\s', lines[j]):
            if blob in lines[j]:
                return text
            j += 1
        if j < len(lines) and re.match(r'^\s+\S', lines[j]):
            raise Refusal('agent_swarm_allowed_signers in config.yml is in a form this command does not edit: add the key by hand')
        lines[i] = 'agent_swarm_allowed_signers:\n'
        lines.insert(j, item)
        return ''.join(lines)
    return text + ('' if text.endswith('\n') or not text else '\n') + 'agent_swarm_allowed_signers:\n' + item


def write_config(config, signer):
    if config.is_symlink() or not config.is_file():
        raise Refusal(f'{config} is missing or is a symbolic link')
    text = config.read_text()
    new = add_signer(set_bool(set_bool(text, 'delegate_cron_enabled'), 'agent_swarm_enabled'), signer)
    if new != text:
        tmp = config.with_name(config.name + '.fleet-sign')
        tmp.write_text(new)
        tmp.chmod(config.stat().st_mode & 0o777)
        os.replace(tmp, config)


def install(home, staged):
    base = home / '.config/laptop-setup'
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
            tmp = target.with_name(target.name + '.fleet-sign')
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, 'wb') as handle:
                handle.write(data)
            os.replace(tmp, target)
            if sha(target.read_bytes()) != sha(data):
                raise StepFailed(f'{target} does not hold what was shown')


def run(step, argv, log, env, cwd=None, interactive=False):
    log.write(f'\n== {step}: {" ".join(argv)}\n')
    log.flush()
    try:
        if interactive:  # the touch prompt and the key's own messages go to the terminal
            result = subprocess.run(argv, env=env, cwd=cwd, stdin=None, stdout=log, stderr=None, check=False)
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
        out('fleet-sign: needs a terminal: the owner reads the staged files and types yes')
        return 2
    try:
        signer, private = read_key(args.key)
        staged = read_staged(home)
        cron = fill_live_proof(staged, now or datetime.now())
        check_placeholders(staged)
        fingerprint = subprocess.run(['ssh-keygen', '-lf', str(private.with_name(private.name + '.pub'))], capture_output=True,
                                     text=True, check=False).stdout.strip() or '(ssh-keygen -l failed)'
        show(home, staged, signer, fingerprint, out)
        if cron:
            out(f'\n@LIVE_PROOF@ in the catalog becomes the cron time "{cron}" (40 minutes from now, local time)')
        if ask('Type yes to install and sign these files: ').strip() != 'yes':
            out('fleet-sign: nothing changed')
            return 2
        write_config(root / 'config.yml', signer)
    except Refusal as err:
        out(f'fleet-sign: refused, nothing changed: {err}')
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
                out(f'fleet-sign: {step} ...')
                run(step, argv, log, env, cwd=root, interactive=interactive)
    except StepFailed as err:
        out(f'fleet-sign: FAILED at {step}: {err}; output in {logpath}')
        return 1
    digests = ', '.join(f'{name} {sha(files[main])[:12]}' for (name, files), main in zip(staged.items(), DIRS.values()))
    out(f'fleet-sign: OK {socket_name()}: delegate-cron and swarm signed and verified ({digests}); delegate-cron status shows tasks')
    return 0


def socket_name():
    return os.uname().nodename.split('.')[0]


if __name__ == '__main__':
    sys.exit(main())
