#!/usr/bin/env python3
"""Allow connected USB devices now and keep them allowed via config.yml.

With USBGuard running, every blocked device is allowed for this session
(usbguard allow-device) and a matching rule is appended to
system_usbguard_extra_rules in config.yml (unless a saved rule already matches the device),
so the next `make apply CHUNK=sys_usbguard` writes it to /etc/usbguard/rules.conf.
rules.conf itself is Ansible-managed, so it is never edited here.

While USBGuard is not running, connected devices are read from sysfs and listed with the rule
that will allow each; those no rule matches are saved to config.yml, so the first provision
already allows them.

If the run is interrupted or fails after devices were allowed, their rules are still saved
(or printed for manual entry when config.yml cannot be written).
Exit status: 0 success, 1 error or the five-round limit was reached, 130 interrupted.
"""
import argparse
import datetime
import fnmatch
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / 'config.yml'
DEFAULTS = ROOT / 'roles/system/defaults/main.yml'
SYSFS = Path('/sys/bus/usb/devices')
KEY = 'system_usbguard_extra_rules'
# usbguard attribute: name followed by a quoted string, a { set } or a bare word
ATTR_RE = re.compile(r'([a-z-]+) ("(?:[^"\\]|\\.)*"|\{[^}]*\}|\S+)')
SAFE_NAME_RE = re.compile(r'^[ -~]*$')
RULE_TOKEN_RE = re.compile(r'"(?:[^"\\]|\\.)*"|[{}]|[^\s{}"]+')
OPERATORS = ('all-of', 'one-of', 'none-of', 'equals', 'equals-ordered', 'match-all')
# The only wildcard forms USBGuard loads: whole trailing fields
VALUE_RE = {'id': re.compile(r'\*:\*|[0-9a-f]{4}:(\*|[0-9a-f]{4})'),
            'with-interface': re.compile(r'[0-9a-f]{2}:(\*:\*|[0-9a-f]{2}:(\*|[0-9a-f]{2}))')}


class _Loader(yaml.SafeLoader):
    pass


def _unsafe(loader, node):
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    return loader.construct_scalar(node)


_Loader.add_constructor('!unsafe', _unsafe)


def load_yaml(text):
    return yaml.load(text, Loader=_Loader) or {}  # noqa: S506 - SafeLoader subclass


def safe_name(name):
    """Return a usbguard name value safe for rules and config.yml, or ''."""
    if not name or not SAFE_NAME_RE.match(name) or any(c in name for c in '"\\{}%#*'):
        return ''
    return name if name.strip() else ''  # USBGuard compares the name as is, trailing spaces included


def unquote(value):
    return re.sub(r'\\(.)', r'\1', value[1:-1]) if value.startswith('"') else value


def parse_device_line(line):
    """Parse one `usbguard list-devices` line into a device dict."""
    number, _, rest = line.partition(':')
    if not number.strip().isdigit():
        return None
    rest = rest.strip()
    target, _, rest = rest.partition(' ')
    attrs = dict(ATTR_RE.findall(rest))
    if 'id' not in attrs or not re.fullmatch(r'[0-9A-Fa-f]{4}:[0-9A-Fa-f]{4}', attrs['id']):
        return None  # never build a rule from a missing, wildcard or malformed id
    name = attrs.get('name', '""')
    return {
        'number': int(number),
        'target': target,
        'id': attrs['id'].lower(),
        'name': safe_name(name[1:-1] if name.startswith('"') else name),
        'product': unquote(name),
        'serial': unquote(attrs.get('serial', '""')),
        'connect_type': unquote(attrs.get('with-connect-type', '""')),
        'interfaces': attrs.get('with-interface', ''),
    }


def format_interfaces(interfaces):
    # Keep duplicates: USBGuard lists one entry per interface descriptor (alternate settings
    # included), and a plain { ... } set only matches a device with the same number of entries.
    interfaces = sorted(interfaces)
    if len(interfaces) == 1:
        return interfaces[0]
    return '{ ' + ' '.join(interfaces) + ' }' if interfaces else ''


def parse_rule(rule):
    """(target, [(attribute, operator, values)]), or None for a line this cannot read."""
    if RULE_TOKEN_RE.sub('', rule).strip():
        return None  # an unclosed quote
    tokens = RULE_TOKEN_RE.findall(rule)
    if not tokens or tokens[0] not in ('allow', 'block', 'reject'):
        return None
    target, tokens = tokens[0], tokens[1:]
    if tokens and re.fullmatch(r'[0-9A-Fa-f*]{1,4}:[0-9A-Fa-f*]{1,4}', tokens[0]):
        tokens.insert(0, 'id')
    attributes = []
    while tokens:
        name = tokens.pop(0)
        if name.startswith('#'):
            break
        if name == 'if':
            attributes.append((name, 'equals', []))  # a condition: not evaluated
            break
        explicit = bool(tokens) and tokens[0] in OPERATORS
        operator = tokens.pop(0) if explicit else 'equals'
        if not tokens or (explicit and tokens[0] != '{'):
            return None
        if tokens[0] == '{':
            if '}' not in tokens:
                return None
            close = tokens.index('}')
            values, tokens = tokens[1:close], tokens[close + 1:]
        else:
            values, tokens = tokens[:1], tokens[1:]
        if not values:
            return None
        if name in ('name', 'serial', 'with-connect-type') and not all(v.startswith('"') for v in values):
            return None
        attributes.append((name, operator, [unquote(v) for v in values]))
    return target, attributes


def rule_matches(rule, device):
    """True or False as USBGuard would decide; None when the rule uses something not checked here."""
    parsed = parse_rule(rule)
    if parsed is None:
        return False  # not a rule USBGuard would load either
    unknown = False
    for name, operator, values in parsed[1]:
        if name == 'label':
            continue
        if name in VALUE_RE:
            have = [device['id']] if name == 'id' else device.get('interfaces', '').strip('{} ').lower().split()
            wanted, same = [v.lower() for v in values], fnmatch.fnmatchcase
            if not all(VALUE_RE[name].fullmatch(v) for v in wanted):
                return False
        elif name in ('name', 'serial', 'with-connect-type'):
            key = {'name': 'product', 'serial': 'serial', 'with-connect-type': 'connect_type'}[name]
            have, wanted = [device.get(key, device.get('name', '') if name == 'name' else '')], values
            same = str.__eq__
        else:
            unknown = True  # hash, parent-hash, via-port, if
            continue
        if operator == 'equals-ordered':
            unknown = True
            continue
        found = [any(same(h, w) for h in have) for w in wanted]
        if operator == 'equals':
            matched = len(have) == len(wanted) and all(found)
        elif operator == 'match-all':
            matched = all(any(same(h, w) for w in wanted) for h in have)
        else:
            matched = {'all-of': all(found), 'one-of': any(found), 'none-of': not any(found)}[operator]
        if not matched:
            return False
    return None if unknown else True


def deciding_rule(device, rules):
    """The rule that settles the device, first match winning: (index, True), (index, None) when an unchecked rule
    before it could decide otherwise, or None when nothing matches."""
    unsure = []
    for index, rule in enumerate(rules):
        result = rule_matches(rule, device)
        if result is None:
            unsure.append(index)
        elif result:
            other = [i for i in unsure if rules[i].split()[0] != rule.split()[0]]
            return (other[0], None) if other else (index, True)
    return (unsure[0], None) if unsure else None


def saved_for_live(device, rules):
    """True when a saved rule already allows this device."""
    found = deciding_rule(device, rules)
    return bool(found) and found[1] is True and rules[found[0]].split()[0] == 'allow'


def build_rule(device):
    parts = ['allow id ' + device['id']]
    if device['name']:
        parts.append('name "%s"' % device['name'])
    if device['interfaces']:
        parts.append('with-interface ' + device['interfaces'])
    return ' '.join(parts)


def descriptor_interfaces(data):
    """Interface types from a raw sysfs `descriptors` blob, one per interface descriptor
    (the list USBGuard builds), or None when the blob is malformed."""
    interfaces, i = [], 0
    while i < len(data):
        length = data[i]
        if length < 2 or i + length > len(data):
            return None
        if data[i + 1] == 4:  # interface descriptor
            if length < 9:
                return None
            interfaces.append('%02x:%02x:%02x' % (data[i + 5], data[i + 6], data[i + 7]))
        i += length
    return interfaces


def read_sysfs(root=SYSFS):
    """Connected devices from sysfs, in the same shape as parse_device_line."""
    devices = []
    for path in sorted(root.glob('*')):
        if ':' in path.name or not (path / 'idVendor').exists():
            continue
        def attr(p, name):
            try:
                return (p / name).read_text().rstrip('\n')
            except (OSError, UnicodeDecodeError):
                return ''
        try:
            interfaces = descriptor_interfaces((path / 'descriptors').read_bytes())
        except OSError:
            interfaces = None
        unreadable_interface = not interfaces  # None (malformed) or [] (no interface descriptors)
        device_id = '%s:%s' % (attr(path, 'idVendor').lower(), attr(path, 'idProduct').lower())
        if not re.fullmatch(r'[0-9a-f]{4}:[0-9a-f]{4}', device_id):
            print('[warn] skipping %s: unreadable or malformed USB id' % path.name, file=sys.stderr)
            continue  # never save a broken rule
        if unreadable_interface:
            print('[warn] skipping %s: unreadable or malformed USB descriptors (a rule would be too broad)' % device_id,
                  file=sys.stderr)
            continue
        devices.append({
            'number': None,
            'target': 'present',
            'id': device_id,
            'name': safe_name(attr(path, 'product')),
            'product': attr(path, 'product'),
            'serial': attr(path, 'serial'),
            'connect_type': attr(path / 'port', 'connect_type'),
            'interfaces': format_interfaces(interfaces),
        })
    return devices


def report_coverage(devices, whitelist, extra):
    """Say what the rules do with each connected device; return how many are left without an allow rule."""
    rules, lines, refused = whitelist + extra, {}, 0
    for device in devices:
        found = deciding_rule(device, rules)
        if not found:
            same_id = [r for r in rules
                       if [v.lower() for n, _, vs in (parse_rule(r) or ('', []))[1] if n == 'id' for v in vs]
                       == [device['id']]]
            verdict = 'no rule' + (' (this one does not match it: %s)' % same_id[0] if same_id else '')
        else:
            index, sure = found
            source = 'default rule' if index < len(whitelist) else 'config.yml'
            if sure is None:
                verdict = 'cannot check %s: %s' % (source, rules[index])
                refused += 1
            elif rules[index].split()[0] != 'allow':
                verdict = 'REFUSED by %s: %s' % (source, rules[index])
                refused += 1
            else:
                verdict = 'allowed by %s: %s' % (source, rules[index])
        key = (device['id'], device.get('product') or device['name'], verdict)
        lines[key] = lines.get(key, 0) + 1
    for (device_id, name, verdict), count in lines.items():
        name = (safe_name(name) or '(no name)') + (' x%d' % count if count > 1 else '')
        print('  %s  %-26s %s' % (device_id, name, verdict))
    return refused


def add_rules_to_config(text, entries):
    """Append (rule, comment) pairs to the KEY list, keeping the rest of the file as is."""
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith('\n'):
        lines[-1] += '\n'

    def item(rule, comment, indent):
        quoted = "'" + rule.replace("'", "''") + "'"
        return '%s- %s  # %s\n' % (indent, quoted, comment)

    start = next((i for i, l in enumerate(lines) if re.match(r'["\']?' + KEY + r'["\']?\s*:', l)), None)
    if start is None:
        return ''.join(lines) + KEY + ':\n' + ''.join(item(r, c, '  ') for r, c in entries)
    value = lines[start].split(':', 1)[1].split('#', 1)[0].strip()
    if value.replace(' ', '').lower() in ('[]', 'null', '~'):
        lines[start] = KEY + ':\n'
    elif value:
        raise ValueError('%s in config.yml is not a block list; add the rules by hand' % KEY)
    end, indent = start + 1, '  '
    for i in range(start + 1, len(lines)):
        stripped = lines[i].strip()
        if not stripped or (stripped.startswith('#') and not lines[i][0].isspace()):
            continue  # blank and column-0 comment lines neither end nor extend the list
        if not lines[i][0].isspace() and not stripped.startswith('- '):
            break
        if stripped.startswith('- '):
            indent = lines[i][:len(lines[i]) - len(lines[i].lstrip())]
        end = i + 1
    lines[end:end] = [item(r, c, indent) for r, c in entries]
    return ''.join(lines)


def write_config(path, new_text, expected, original):
    """Replace path with new_text, an edit of original; refuse when the file no longer holds original."""
    rules = load_yaml(new_text).get(KEY) or []
    if list(rules) != expected:
        raise ValueError('config.yml edit did not produce the expected rule list; nothing written')
    path = path.resolve()  # write through a symlinked config.yml instead of replacing the link
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.config.yml.')
    try:
        with os.fdopen(fd, 'w') as handle:
            handle.write(new_text)
        os.chmod(tmp, mode)
        if path.read_text() != original:  # edited while the prompts were open: never write over that edit
            raise ValueError('%s changed while make usb-add ran, so nothing was written over that edit: add the '
                             'listed rules to it by hand' % path.name)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:  # already renamed into place
            pass
        raise


def uncovered(devices, rules):
    """(devices no rule allows, devices a rule cannot be checked against) for the connected devices."""
    missing = unsure = 0
    for device in devices:
        found = deciding_rule(device, rules)
        if not found:
            missing += 1
        elif found[1] is None:
            unsure += 1
        elif rules[found[0]].split()[0] != 'allow':
            unsure += 1  # a block or reject rule decides it: make usb-add saves nothing for it, so it is not this step's to do
    return missing, unsure


def usbguard_active():
    if not shutil.which('usbguard'):
        return False
    return subprocess.run(['systemctl', 'is-active', '--quiet', 'usbguard'], check=False).returncode == 0


def blocked_devices():
    out = subprocess.run(['sudo', 'usbguard', 'list-devices', '--blocked'],
                         check=True, capture_output=True, text=True, errors='replace').stdout
    return [d for d in map(parse_device_line, out.split('\n')) if d]


def confirm(prompt, assume_yes):
    if assume_yes:
        return True
    try:
        return input(prompt + ' [y/N] ').strip().lower() in ('y', 'yes')
    except EOFError:
        return False


def next_step():
    print('Only connected devices were checked: plug in anything else you use (YubiKeys, dock, drives) and run '
          'make usb-add again.\nThen, at a terminal: make apply CHUNK=sys_usbguard   (writes /etc/usbguard/rules.conf)')


def sysfs_devices(root=SYSFS):
    return sum(1 for path in root.glob('*') if ':' not in path.name and (path / 'idVendor').exists())


def check(config_path):
    """Exit status for --check: 0 every connected device has an allow rule, 1 one lacks it, 2 unknown (USBGuard is running:
    the blocked list needs root, and it also keeps devices that were present at its first start; a config that cannot be
    read; a device with an unreadable descriptor; a block rule that decides one)."""
    try:
        config = load_yaml(config_path.read_text())
        whitelist = config.get('system_usbguard_whitelist')
        if whitelist is None:
            whitelist = load_yaml(DEFAULTS.read_text()).get('system_usbguard_whitelist', [])
        extra = config.get(KEY) or []
        if not isinstance(whitelist, list) or not isinstance(extra, list) or not all(isinstance(r, str) for r in whitelist + extra):
            return 2
        rules = whitelist + extra
    except (OSError, UnicodeDecodeError, yaml.YAMLError, AttributeError):
        return 2
    if usbguard_active():
        print('USBGuard is running: what it blocks needs root to list')
        return 2
    devices = read_sysfs()
    missing, unsure = uncovered(devices, rules)
    unsure += max(sysfs_devices() - len(devices), 0)
    print('%d connected device(s) without an allow rule, %d that cannot be checked' % (missing, unsure))
    return 1 if missing else 2 if unsure else 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('-y', '--yes', action='store_true', help='do not ask for confirmation')
    parser.add_argument('--config', type=Path, default=CONFIG)
    parser.add_argument('--check', action='store_true',
                        help='change nothing: exit 0 when every connected device has an allow rule, 1 when one lacks it, 2 when unknown')
    args = parser.parse_args(argv)

    if args.check:
        sys.exit(check(args.config))
    if not args.config.exists():
        sys.exit('ERROR: %s not found; copy default.config.yml first' % args.config)
    if not os.access(args.config.resolve().parent, os.W_OK) or not os.access(args.config, os.R_OK | os.W_OK):
        sys.exit('ERROR: cannot read and write %s; fix permissions before allowing any device' % args.config)
    text = args.config.read_text()
    config = load_yaml(text)
    if not isinstance(config, dict):
        sys.exit('ERROR: %s is not a YAML mapping' % args.config)
    if config.get(KEY) is not None and not isinstance(config.get(KEY), list):
        sys.exit('ERROR: %s must be a list in config.yml' % KEY)
    existing = list(config.get(KEY) or [])
    whitelist = config.get('system_usbguard_whitelist')
    if whitelist is None:  # an explicit empty list is honoured
        whitelist = load_yaml(DEFAULTS.read_text()).get('system_usbguard_whitelist', [])
    if not isinstance(whitelist, list) or not isinstance(config.get(KEY) or [], list) \
            or not all(isinstance(rule, str) for rule in whitelist + existing):
        sys.exit('ERROR: system_usbguard_whitelist and %s must be lists of strings in config.yml' % KEY)
    live = usbguard_active()
    refused = 0
    if not live:
        state = 'installed but not running' if shutil.which('usbguard') else 'not installed yet'
        print('USBGuard is %s, so nothing is blocked now. What its rules do with the connected devices:' % state)
        refused = report_coverage(read_sysfs(), whitelist, existing)

    # Dry-run the real edit so an unsupported layout fails before any device is allowed
    probe = 'allow id 0000:0000'
    if list(load_yaml(add_rules_to_config(text, [(probe, 'probe')])).get(KEY) or []) != existing + [probe]:
        sys.exit('ERROR: cannot edit %s in %s safely; add the rules by hand' % (KEY, args.config))
    today = datetime.date.today().isoformat()
    added = []
    allowed_numbers = set()  # live devices already allowed in this run
    capped = finalizing = declined = False
    def save():
        write_config(args.config, add_rules_to_config(text, added), existing + [r for r, _ in added], text)

    try:
        for _ in range(5):  # allowing a hub can reveal blocked devices behind it
            if live:
                devices = [d for d in blocked_devices() if d['number'] not in allowed_numbers]
            else:
                devices = [d for d in read_sysfs()
                           if not deciding_rule(d, whitelist + existing + [r for r, _ in added])]
            new = []
            for device in devices:
                rule = build_rule(device)
                if saved_for_live(device, whitelist + existing + [r for r, _ in added]) or rule in [r for r, _, _ in new]:
                    if live:
                        new.append((None, None, device))  # already saved: allow it for this session only
                else:
                    new.append((rule, device['name'] or device['id'], device))
            if not new:
                break
            print('\nDevices to allow:' if live else '\nDevices to save:')
            for rule, _, device in new:
                print('  %-10s %s' % (device['id'], rule or '(rule already saved)'))
            question = 'Allow these and save any new rules to config.yml?' if live else 'Save these rules to config.yml?'
            if not confirm(question, args.yes):
                declined = True
                break
            for rule, label, device in new:
                if live:
                    subprocess.run(['sudo', 'usbguard', 'allow-device', str(device['number'])], check=True)
                    allowed_numbers.add(device['number'])
                if rule:
                    added.append((rule, '%s, added by make usb-add %s' % (label, today)))
            if not live:
                break
            time.sleep(1)
        else:
            if live and [d for d in blocked_devices() if d['number'] not in allowed_numbers]:
                capped = True
                print('WARNING: stopped after 5 rounds; more devices are still blocked, run make usb-add again.', file=sys.stderr)
        if not added:
            if allowed_numbers:
                print('Allowed %d device(s) for this session; their rules were already saved.' % len(allowed_numbers))
                print('To write the saved rules: make apply CHUNK=sys_usbguard')
            elif declined:
                print('Declined: nothing was allowed or saved.')
            elif live:
                print('No connected device is blocked: nothing to add.')
            else:
                print('\nNothing to add: %s' % ('see the rules above that need a look.' if refused
                                               else 'every connected device already has a rule.'))
                next_step()
            return 1 if capped else 0
        finalizing = True
        save()
    except BaseException:
        if added and finalizing:
            print('Add these to %s by hand:' % KEY, file=sys.stderr)
            for rule, _ in added:
                print("  - '%s'" % rule.replace("'", "''"), file=sys.stderr)
        elif added:  # keep rules for devices already allowed
            try:
                save()
                print('Saved %d rule(s) allowed before the failure.' % len(added), file=sys.stderr)
            except (ValueError, OSError) as exc:
                print('ERROR: could not save rules: %s' % exc, file=sys.stderr)
                print('Add these to %s by hand:' % KEY, file=sys.stderr)
                for rule, _ in added:
                    print("  - '%s'" % rule.replace("'", "''"), file=sys.stderr)
        raise
    print('\nSaved %d rule(s) to %s (%s).' % (len(added), args.config.name, KEY))
    print('Review them, then:')
    next_step()
    return 1 if capped else 0


def run():
    try:
        return main()
    except KeyboardInterrupt:
        sys.exit(130)
    except (ValueError, OSError, yaml.YAMLError, subprocess.CalledProcessError) as exc:
        sys.exit('ERROR: %s' % exc)


if __name__ == '__main__':
    sys.exit(run())
