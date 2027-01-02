#!/usr/bin/env python3
"""Compile persistent kernel and GRUB arguments without evaluating shell data."""
from collections import Counter
import json
from pathlib import Path
import re
import shlex
import stat
import sys


def merge_arguments(text, settings):
    pattern = re.compile(r'''(?:[^\s"'\\]+|\\.|"(?:[^"\\]|\\.)*"|'[^']*')+''')
    tokens, position = [], 0
    for match in pattern.finditer(text):
        if text[position:match.start()].strip():
            raise ValueError('Malformed boot argument quoting')
        tokens.append(match.group())
        position = match.end()
    if text[position:].strip():
        raise ValueError('Malformed boot argument quoting')
    values = []
    for token in tokens:
        decoded = shlex.split(token)
        if len(decoded) != 1:
            raise ValueError('Malformed boot argument')
        key, _, value = decoded[0].partition('=')
        if key in {'BOOT_IMAGE', 'lockdown', 'vsyscall', 'init_on_free', 'page_alloc.shuffle'}:
            continue
        if key == 'intel_iommu' and settings['intel']:
            continue
        # The AMD driver has no amd_iommu=on (it logs 'Unknown option'; the IOMMU is on by default).
        # Earlier runs added it, so drop exactly that token and keep any other amd_iommu= value.
        if decoded[0] == 'amd_iommu=on':
            continue
        if key == 'iommu' and (settings['passthrough'] or value == 'pt'):
            continue
        if key == 'rd.luks.key' and settings['remove_luks_key']:
            continue
        # Same policy as the grubby discard removal, so kernel installs and
        # grub2-mkconfig do not restore what that task removed.
        if not settings['luks_discards'] and key == 'rd.luks.allow-discards':
            continue
        if not settings['luks_discards'] and key == 'rd.luks.options':
            kept = [opt for opt in value.split(',') if opt != 'discard']
            if len(kept) != len(value.split(',')):
                if not kept:
                    continue
                token = key + '=' + ','.join(kept)
        values.append(token)
    mode = settings['lockdown']
    if mode not in {'', 'none', 'integrity', 'confidentiality'}:
        raise ValueError('Invalid lockdown mode')
    if mode:
        values.append('lockdown=' + mode)
    values.append('vsyscall=none')
    if settings['init_on_free']:
        values.append('init_on_free=1')
    values.append('page_alloc.shuffle=1')
    if settings['intel']:
        values.append('intel_iommu=on')
    if settings['passthrough'] and (settings['amd'] or settings['intel']):
        values.append('iommu=pt')
    # grub2-mkconfig can reorder equivalent arguments. Keep its text when
    # the complete token multiset already matches the enforced policy.
    if Counter(tokens) == Counter(values):
        return text.rstrip('\r\n')
    return ' '.join(values)


def extract_grub_cmdline(text):
    lines = text.splitlines()
    positions = [i for i, line in enumerate(lines) if re.match(r'^\s*(?:export\s+)?GRUB_CMDLINE_LINUX=', line)]
    if len(positions) > 1:
        raise ValueError('Multiple GRUB_CMDLINE_LINUX assignments')
    if not positions:
        return None
    _, value = lines[positions[0]].split('=', 1)
    value = value.strip()
    if not value or value[0] not in {'"', "'"} or value[-1] != value[0]:
        raise ValueError('GRUB_CMDLINE_LINUX must use one quoted assignment')
    return value[1:-1]


def merge_grub(text, settings):
    lines = text.splitlines()
    positions = [i for i, line in enumerate(lines) if re.match(r'^\s*(?:export\s+)?GRUB_CMDLINE_LINUX=', line)]
    value = extract_grub_cmdline(text)
    if positions:
        index = positions[0]
        prefix, raw = lines[index].split('=', 1)
        quote = raw.strip()[0]
        lines[index] = prefix + '=' + quote + merge_arguments(value, settings) + quote
    else:
        lines.append('GRUB_CMDLINE_LINUX="' + merge_arguments('', settings) + '"')
    return '\n'.join(lines) + '\n'


def grubby_will_rewrite(info, settings):
    if not settings.get('grubby_active'):
        return False
    mode = settings['lockdown']
    return any([
        'lockdown=' in info and (not mode or ('lockdown=' + mode) not in info),
        bool(mode) and ('lockdown=' + mode) not in info,
        'amd_iommu=on' in info,
        settings['intel'] and 'intel_iommu=on' not in info,
        settings['passthrough'] and (settings['amd'] or settings['intel']) and 'iommu=pt' not in info,
        not settings['passthrough'] and 'iommu=pt' in info,
        'vsyscall=none' not in info,
        settings['init_on_free'] and 'init_on_free=1' not in info,
        not settings['init_on_free'] and 'init_on_free=1' in info,
        'page_alloc.shuffle=1' not in info,
        settings['remove_luks_key'] and 'rd.luks.key' in info,
        not settings['luks_discards'] and 'rd.luks.allow-discards' in info,
        not settings['luks_discards'] and 'rd.luks.options=discard' in info,
    ])


def has_sed_unsafe_chars(text):
    return '&' in text or '\\' in text


def grubby_unsafe_sources(settings, kernel_text=None, grub_cmdline=None,
                          bls_dir=Path('/boot/loader/entries'), grubenv=Path('/boot/grub2/grubenv')):
    """Return boot argument sources that installed grubby's sed/read would corrupt."""
    info = settings.get('grubby_info', '')
    if not grubby_will_rewrite(info, settings):
        return []
    unsafe = []
    # grubby updates /etc/kernel/cmdline via `read` (no -r) + `echo`, keeping '&' and mangling '\'.
    if kernel_text is not None and '\\' in kernel_text:
        unsafe.append('/etc/kernel/cmdline')
    if not settings.get('grubby_no_etc_grub') and grub_cmdline is not None and has_sed_unsafe_chars(grub_cmdline):
        unsafe.append('/etc/default/grub')
    if bls_dir.is_dir():
        for entry in sorted(bls_dir.glob('*.conf')):
            if entry.is_file() and any(
                has_sed_unsafe_chars(opt)
                for opt in re.findall(r'^[ \t]*options[ \t]+(.*)$', entry.read_text(errors='replace'), re.M)
            ):
                unsafe.append(str(entry))
    if grubenv.is_file() and any(
        has_sed_unsafe_chars(opt)
        for opt in re.findall(r'^kernelopts=(.*)$', grubenv.read_text(errors='replace'), re.M)
    ):
        unsafe.append(str(grubenv))
    if any(has_sed_unsafe_chars(val) for val in re.findall(r'^(?:args|root)="(.*)"$', info, re.M)):
        unsafe.append('grubby --info=DEFAULT')
    return unsafe


def read_config(path):
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_mode & 0o022:
        raise ValueError('Boot configuration must be a root-owned non-writable regular file')
    return path.read_text(), format(stat.S_IMODE(metadata.st_mode), '04o')


def summarize(before, after):
    """Arguments added and removed, with key material references redacted."""
    def redact(token):
        key = token.partition('=')[0]
        return key + '=<redacted>' if key == 'rd.luks.key' else token
    old, new = Counter(before.split()), Counter(after.split())
    return {'added': sorted(redact(t) for t in (new - old).elements()),
            'removed': sorted(redact(t) for t in (old - new).elements())}


def main():
    settings = json.loads(sys.argv[1])
    kernel = Path('/etc/kernel/cmdline')
    kernel_exists = kernel.exists() or kernel.is_symlink()
    current, kernel_mode = read_config(kernel) if kernel_exists else (Path('/proc/cmdline').read_text(), '0644')
    merged = merge_arguments(current, settings)
    result = {'kernel': merged + '\n', 'kernel_mode': kernel_mode, 'kernel_exists': kernel_exists,
              'summary': summarize(current, merged)}
    grub = Path('/etc/default/grub')
    grub_cmdline = None
    if grub.exists() or grub.is_symlink():
        grub_text, grub_mode = read_config(grub)
        grub_cmdline = extract_grub_cmdline(grub_text)
        result.update(grub=merge_grub(grub_text, settings), grub_mode=grub_mode)
    result['grubby_unsafe'] = grubby_unsafe_sources(
        settings, kernel_text=current if kernel_exists else None, grub_cmdline=grub_cmdline)
    print(json.dumps(result))


if __name__ == '__main__':
    main()
