"""Plan TMOUT changes. Ansible performs the atomic writes and honors check mode."""
from base64 import b64encode
import json
from pathlib import Path
import re
import stat
import sys

root, seconds, distro, target, header = sys.argv[1:]
enabled, debian = int(seconds) > 0, distro == 'debian'
profile = Path(root, 'profile.d/tmout.sh')
bash = Path(root, 'bash.bashrc')
zsh = Path(root, 'zsh/zshrc' if debian else 'zshrc')
writes, warnings = [], []

fixed = (f'# {header}\n# Auto-logout after 10 minutes of inactivity (CIS 5.5.5 requires <=900s)\n'
         'readonly TMOUT=600\nexport TMOUT\n')
script = (f'# {header}\n# Auto-logout after inactivity (CIS 5.5.5 requires <=900s). Override system_tmout in config.yml.\n'
          'readonly TMOUT={}\nexport TMOUT\n')
# Fedora zsh may already have sourced profile.d/tmout.sh. Keep typeset at column one for verification.
zguard = '[[ ${(t)TMOUT-} == *readonly* ]] ||'
zline = 'typeset -xr TMOUT={}  # CIS 5.5.5'
old_zline = 'TMOUT={}; export TMOUT  # CIS 5.5.5'
readonly = 'readonly TMOUT={}  # CIS 5.5.5'
export = 'export TMOUT  # CIS 5.5.5'
marker = 'ANSIBLE MANAGED BLOCK: CIS 5.5.5 session timeout'
begin, end = f'# BEGIN {marker}', f'# END {marker}'
old_block = f'{begin}\n{readonly}\n{export}\n{end}'
block = f'{begin}\ncase $- in *i*)\n{readonly}\n{export}\n;;\nesac\n{end}'


def ours(text, *forms):
    value = re.search(r'TMOUT=([1-9][0-9]*)', text)
    return value and any(text == form.format(value[1]) for form in forms)


def mentions(text):
    return any('TMOUT' in line and not line.lstrip().startswith('#') for line in text.split('\n'))


def mode(path):
    return stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644


def read(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        warnings.append(f'keeping unmanaged {path}')
        return None
    if not path.exists():
        return ''
    if enabled and not mode(path) & stat.S_IROTH:
        warnings.append(f'{path} is not world-readable')
    return path.read_bytes().decode(errors='surrogateescape')


def write(path, old, new):
    if old != new:
        content = b64encode(new.encode(errors='surrogateescape')).decode()
        writes.append(dict(path=str(path), content=content, mode=f'{mode(path):04o}'))


def startup(path, *forms, blocked=False):
    text = read(path)
    if text is None:
        return False
    lines = text.split('\n')
    if path == bash and (marks := [i for i, line in enumerate(lines) if line in (begin, end)]):
        pair = slice(marks[0], marks[-1] + 1)
        body = '\n'.join(lines[pair])
        if len(marks) != 2 or not ours(body, *forms):
            warnings.append(f'keeping unmanaged {path} (malformed TMOUT block)')
            return False
        lines[pair] = [body]  # Treat the whole block as one entry.

    # Bash must set TMOUT before any local startup code can return.
    kept, position = [], 0 if path == bash else None
    for i, line in enumerate(lines):
        if ours(line, *forms):
            if position is None:
                position = len(kept)
        elif path == zsh and line == zguard and i + 1 < len(lines) and ours(lines[i + 1], zline):
            continue  # Only the guard immediately before our typeset belongs to us.
        elif path == bash and line == export and i and ours(lines[i - 1], readonly):
            continue  # Only the export accompanying an old assignment belongs to us.
        else:
            kept.append(line)
    if mentions('\n'.join(kept)):
        warnings.append(f'keeping unmanaged {path}')
        if enabled:
            return False
    if enabled and blocked:
        return False
    if enabled:
        if position is None:
            if kept[-1:] != ['']:
                kept.append('')
            position = len(kept) - 1
        kept.insert(position, forms[0].format(seconds))
        if path == zsh:
            kept.insert(position, zguard)
    write(path, text, '\n'.join(kept))
    return True


# Writing profile.d in a privileged container can crash PID 1 via PAM.
remove_profile = blocked = False
if not enabled or target == 'host':
    old = read(profile)
    if old is None:
        blocked = True
    elif profile.exists() and old != fixed and not ours(old, script, script.replace('readonly ', '')):
        warnings.append(f'keeping unmanaged {profile}')
        blocked = mentions(old)
    elif enabled and not debian:
        write(profile, old, script.format(seconds))
    else:
        remove_profile = profile.exists()

if debian:
    replaced = startup(bash, block, old_block, readonly, blocked=blocked)
    if enabled and (not replaced or not mode(bash) & stat.S_IROTH):
        remove_profile = False
startup(zsh, zline, old_zline)
print(json.dumps(dict(writes=writes, warnings=warnings, remove_profile=remove_profile,
                      create_zsh_dir=enabled and debian and not zsh.parent.exists())))
