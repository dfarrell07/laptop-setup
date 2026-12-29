#!/usr/bin/env python3
"""Drift checks for browser control by agents (docs/chrome.md). Read-only except `record`.

Usage: browser-guard.py record BASELINE [--accept]
                                          record every native messaging host (manifest, target, its SHA-256, origins);
                                          with a baseline, one that `hosts` would report is held (prints `held` and
                                          its lines, writes nothing) unless --accept
       browser-guard.py hosts BASELINE    print one line per host that is new since the baseline or changed
       browser-guard.py extension         print each profile with the Playwright extension; ?FOLDER: unlistable
       browser-guard.py cic HOME...       print each Claude home whose .claude.json has claudeInChromeDefaultEnabled true
       browser-guard.py agents-profile DATA_DIR NAME CONTEXT DOMAINS
                                          print STATUS|DETAIL for the agents' Chrome profile (agents-chrome-profile)

The browser directories are the Chromium-family user data dirs Claude Code itself installs its native host into, under
$HOME. `hosts` accepts Claude Code's own host (com.anthropic.claude_code_browser_extension, for the Claude extension
only, pointing at <a Claude home>/chrome/chrome-native-host) by its manifest, whatever the baseline says, since every
Claude Code update rewrites that target; a manifest of that name that differs is checked like any other host.
"""
import hashlib
import json
import os
import re
import sys
import tempfile

LINUX_ROOTS = ['.config/google-chrome', '.config/chromium', '.config/BraveSoftware/Brave-Browser',
               '.config/microsoft-edge', '.config/vivaldi', '.config/opera']
MACOS_ROOTS = ['Library/Application Support/Google/Chrome', 'Library/Application Support/Chromium',
               'Library/Application Support/BraveSoftware/Brave-Browser', 'Library/Application Support/Microsoft Edge',
               'Library/Application Support/Vivaldi', 'Library/Application Support/com.operasoftware.Opera',
               'Library/Application Support/Arc/User Data']
PLAYWRIGHT_EXTENSION = 'mmlmfjhmonkocbjadbfplnigmagldckm'
CLAUDE_HOST = 'com.anthropic.claude_code_browser_extension.json'
CLAUDE_EXTENSION = 'fcoeoabgfenejglbffodgkkbkcdhcgfn'
CLAUDE_ORIGIN = 'chrome-extension://%s/' % CLAUDE_EXTENSION
# the profile directory chrome-agents opens when no profile has the agents profile's name (Chrome creates it)
AGENTS_DIRECTORY = 'Agents'
# Chrome's own System and Guest profiles hold Preferences but are no window the owner signs in to
INTERNAL_PROFILES = {'System Profile', 'Guest Profile'}


def roots():
    home = os.path.expanduser('~')
    return [os.path.join(home, root) for root in (MACOS_ROOTS if sys.platform == 'darwin' else LINUX_ROOTS)]


def sha256(path):
    try:
        with open(path, 'rb') as handle:
            return hashlib.sha256(handle.read()).hexdigest()
    except OSError:
        return None


def manifests():
    """{manifest path: {'path': target, 'sha256': target hash or None, 'allowed_origins': the extensions that may start
    it, sorted}} for every native messaging host."""
    found = {}
    for root in roots():
        directory = os.path.join(root, 'NativeMessagingHosts')
        try:
            names = sorted(os.listdir(directory))
        except OSError:
            continue
        for name in names:
            if not name.endswith('.json'):
                continue
            manifest = os.path.join(directory, name)
            try:
                with open(manifest, encoding='utf-8') as handle:
                    data = json.load(handle)
                target, origins = data.get('path'), data.get('allowed_origins')
            except (OSError, ValueError, AttributeError):
                target = origins = None
            target = target if isinstance(target, str) else None
            origins = sorted(map(str, origins)) if isinstance(origins, list) else None
            found[manifest] = {'path': target, 'sha256': sha256(target) if target else None, 'allowed_origins': origins}
    return found


def claude_host(manifest):
    """Claude Code's own host as Claude Code writes it: its name, stdio, only the Claude extension's origin, and a
    target (followed through symlinks) under a Claude home. Claude rewrites the target on every update, so it is
    checked by place, not by hash."""
    if os.path.basename(manifest) != CLAUDE_HOST:
        return False
    try:
        with open(manifest, encoding='utf-8') as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict) or not isinstance(data.get('path'), str):
        return False
    if (data.get('name') != CLAUDE_HOST[:-len('.json')] or data.get('type') != 'stdio'
            or data.get('allowed_origins') != [CLAUDE_ORIGIN]):
        return False
    # The manifest names <a Claude home>/chrome/chrome-native-host, a script Claude Code rewrites on each update to
    # exec its current binary. Followed through symlinks, it must stay in a Claude home or Claude's own install
    # (~/.local/share/claude, which holds the versioned binaries).
    homes = {os.path.expanduser('~'), os.path.realpath(os.path.expanduser('~'))}
    pattern = r'/\.claude(-[A-Za-z0-9_-]+)?/chrome/chrome-native-host'
    target = os.path.normpath(data['path'])
    if not any(re.fullmatch(re.escape(home) + pattern, target) for home in homes):
        return False
    real = os.path.realpath(target)
    install = os.path.realpath(os.path.expanduser('~/.local/share/claude')) + os.sep
    return (any(re.fullmatch(re.escape(home) + pattern, real) for home in homes) or real.startswith(install))


def record(baseline, accept=False):
    current = manifests()  # read once: a host that appears after the check must not be recorded unheld
    if not accept and os.path.lexists(baseline):
        found = list(drift(baseline, current))
        if found:
            print('held', *found, sep='\n')
            return
    data = json.dumps(current, indent=2, sort_keys=True) + '\n'
    try:
        with open(baseline, encoding='utf-8') as handle:
            if handle.read() == data:
                print('unchanged')
                return
    except OSError:
        pass
    os.makedirs(os.path.dirname(baseline), mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(baseline), prefix='.native-hosts-')
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        handle.write(data)
    os.chmod(tmp, 0o600)
    os.replace(tmp, baseline)
    print('changed')


def hosts(baseline):
    for line in drift(baseline):
        print(line)


def drift(baseline, current=None):
    try:
        with open(baseline, encoding='utf-8') as handle:
            known = json.load(handle)
    except (OSError, ValueError):
        known = {}
    if not isinstance(known, dict):
        known = {}
    for manifest, now in (manifests() if current is None else current).items():
        then = known.get(manifest)
        if not isinstance(then, dict):
            then = None
        if claude_host(manifest):
            continue
        if then is None:
            yield 'new: %s runs %s' % (manifest, now['path'])
        elif then.get('path') != now['path'] or then.get('sha256') != now['sha256']:
            yield 'changed: %s runs %s' % (manifest, now['path'])
        # a baseline from before origins were recorded has none to compare: the next apply records them
        elif 'allowed_origins' in then and then['allowed_origins'] != now['allowed_origins']:
            yield 'changed: %s runs %s, for other extensions than recorded' % (manifest, now['path'])


def extension():
    """Each profile holding the Playwright extension; a browser folder that cannot be listed as ?folder (macOS keeps
    other apps' data from a background job), so that no finding is not taken for a clean check."""
    for root in roots():
        try:
            profiles = sorted(os.listdir(root))
        except PermissionError:
            print('?' + root)
            continue
        except OSError:
            continue
        for profile in profiles:
            if os.path.isdir(os.path.join(root, profile, 'Extensions', PLAYWRIGHT_EXTENSION)):
                print(os.path.join(root, profile))


def cic(homes):
    for home in homes:
        try:
            with open(os.path.join(home, '.claude.json'), encoding='utf-8') as handle:
                if json.load(handle).get('claudeInChromeDefaultEnabled') is True:
                    print(home)
        except (OSError, ValueError, AttributeError):
            continue


MAX_JSON = 64 * 1024 * 1024  # Chrome's own files stay far below; a larger one is not read
SHOWN_DIRECTORY = re.compile(r'Default|Profile \d+|Agents')


def read_object(path):
    """A JSON object from path; {} when the file is absent, None when it cannot be read, is too large, nests too
    deeply or is not an object."""
    try:
        with open(path, encoding='utf-8') as handle:
            if os.fstat(handle.fileno()).st_size > MAX_JSON:
                return None
            data = json.loads(handle.read(MAX_JSON + 1))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def directories(names):
    """Profile directories as the check prints them: Chrome's own names (Default, Profile N, Agents) as they are,
    any other name only counted, since a directory name can be anything."""
    shown = sorted(n for n in names if SHOWN_DIRECTORY.fullmatch(n))
    hidden = len(names) - len(shown)
    return ', '.join(shown + (['%d other profile(s)' % hidden] if hidden else []))


def has_claude_extension(prefs):
    """Whether a profile's preferences list the Claude extension (macOS and Windows keep extension settings in Secure
    Preferences). State 2 is an external extension the user uninstalled. Chrome leaves an empty entry behind after an
    uninstall (seen on macOS in Secure Preferences), so only an entry with an install location or path counts."""
    for data in prefs:
        extensions = data.get('extensions') if isinstance(data, dict) else None
        settings = extensions.get('settings') if isinstance(extensions, dict) else None
        entry = settings.get(CLAUDE_EXTENSION) if isinstance(settings, dict) else None
        if isinstance(entry, dict) and entry.get('state') != 2 and ('location' in entry or 'path' in entry):
            return True
    return False


def account_domains(prefs, info):
    """The email domain of each Google account signed in to a profile: Preferences' account_info and Local State's
    user_name. Only domains leave this function, never an address."""
    emails = set()
    accounts = prefs.get('account_info') if isinstance(prefs, dict) else None
    for account in accounts if isinstance(accounts, list) else []:
        if isinstance(account, dict) and isinstance(account.get('email'), str):
            emails.add(account['email'].strip().lower())
    if isinstance(info, dict) and isinstance(info.get('user_name'), str):
        emails.add(info['user_name'].strip().lower())
    return [email.rpartition('@')[2] for email in sorted(emails) if '@' in email]


def in_domains(domain, domains):
    return any(domain == d or domain.endswith('.' + d) for d in domains)


def agents_profile(data_dir, name, context, domains):
    """(status, detail) for the agents' Chrome profile: the profile named NAME in Local State (else the directory
    AGENTS_DIRECTORY, which chrome-agents creates). Reads only Local State and each profile's Preferences and Secure
    Preferences; the detail names profile directories and account domains, never an address."""
    domains = sorted({d.strip().lower().lstrip('@') for d in domains if d.strip()})
    run = 'run chrome-agents and sign in (docs/chrome.md)'
    if context not in ('work', 'personal'):
        return 'WARN', 'agents_chrome_context is %r; set work or personal in config.yml' % context
    if not os.path.isdir(data_dir):
        return 'WARN', 'no Chrome profile named %r yet: %s' % (name, run)
    local_state = os.path.join(data_dir, 'Local State')
    state = read_object(local_state)
    if state is None:
        try:
            open(local_state, 'rb').close()
        except PermissionError:  # macOS keeps another app's data from a background (launchd) job
            return 'WARN', "cannot read Chrome's Local State: permission denied"
        except OSError:
            pass
        return 'WARN', "cannot read Chrome's Local State; quit Chrome and re-run"
    profile = state.get('profile')
    cache = profile.get('info_cache') if isinstance(profile, dict) else None
    cache = ({k: v for k, v in cache.items() if isinstance(v, dict) and safe_dir(k) and k not in INTERNAL_PROFILES}
             if isinstance(cache, dict) else {})
    matches = sorted(k for k, v in cache.items() if v.get('name') == name)
    if len(matches) > 1:
        return 'WARN', ('%d Chrome profiles are named %r (%s): rename or delete all but one, chrome-agents refuses to '
                        'choose' % (len(matches), name, directories(matches)))
    if not matches and AGENTS_DIRECTORY in cache:
        matches = [AGENTS_DIRECTORY]
    if not matches:
        return 'WARN', 'no Chrome profile named %r: %s' % (name, run)
    agents = matches[0]

    problems = []
    others, unreadable = [], []
    try:
        on_disk = [d for d in os.listdir(data_dir)
                   if safe_dir(d) and os.path.isfile(os.path.join(data_dir, d, 'Preferences'))]
    except OSError:
        on_disk = []
        problems.append('cannot list its data directory, so other profiles there are unknown')
    agents_prefs = None
    for directory in sorted((set(cache) | set(on_disk)) - INTERNAL_PROFILES):
        prefs = read_object(os.path.join(data_dir, directory, 'Preferences'))
        secure = read_object(os.path.join(data_dir, directory, 'Secure Preferences'))
        if directory == agents:
            agents_prefs = prefs
        if prefs is None or secure is None:
            unreadable.append(directory)
            continue
        if directory != agents and has_claude_extension([prefs, secure]):
            others.append(directory)
        elif directory == agents and not has_claude_extension([prefs, secure]):
            problems.append('Claude in Chrome is not installed in it: install it by hand there')

    found = account_domains(agents_prefs or {}, cache.get(agents))
    work = [d for d in found if in_domains(d, domains)]
    other = [d for d in found if not in_domains(d, domains)]
    summary = '%s (%s, %s context): %d signed-in account(s), work %d%s, other %d%s' % (
        agents if SHOWN_DIRECTORY.fullmatch(agents) else 'The agents profile', repr(name), context, len(found),
        len(work), ' [%s]' % ', '.join(sorted(set(work))) if work else '',
        len(other), ' [%s]' % ', '.join(sorted(set(other))) if other else '')
    if agents in unreadable:
        problems.insert(0, 'cannot read its Preferences; quit Chrome and re-run')
    if context == 'personal' and work:
        problems.append('a personal-only profile has %d account(s) in agents_chrome_work_domains: sign them out'
                        % len(work))
    if context == 'work' and not domains:
        problems.append('set agents_chrome_work_domains in config.yml')
    elif context == 'work' and not work:
        problems.append('no signed-in account in agents_chrome_work_domains: sign in to your work account there')
    if others:
        problems.append('Claude in Chrome is also installed in %s: remove it there' % directories(others))
    rest = [d for d in unreadable if d != agents]
    if rest:
        problems.append('cannot read the preferences of %s, so Claude in Chrome there is unknown' % directories(rest))
    if problems:
        return 'WARN', summary + ' — ' + '; '.join(problems) + ' (docs/chrome.md)'
    return 'PASS', summary + '; Claude in Chrome installed there only'


def safe_dir(name):
    return isinstance(name, str) and name not in ('', '.', '..') and '/' not in name and '\\' not in name


def button_name(info):
    """The name Chrome shows for a profile: the Google account's name while the profile keeps a default name
    ("Person 1"), else its own; '' when none, or when it holds an @ (it could be an address)."""
    shown = info.get('name')
    if info.get('is_using_default_name'):
        shown = next((n for n in (info.get('gaia_given_name'), info.get('gaia_name')) if isinstance(n, str) and n.strip()),
                     shown)
    return shown if isinstance(shown, str) and '@' not in shown else ''


def profiles(data_dir, name):
    """One dict per Chrome profile for chrome-agents --setup: directory, display name, whether it is the agents
    profile, whether Chrome itself is signed in (Local State user_name), the domains of its signed-in Google accounts
    and whether Claude in Chrome is installed (None: unreadable). Domains only, never an address. None when Local
    State cannot be read."""
    if not os.path.isdir(data_dir):
        return []
    state = read_object(os.path.join(data_dir, 'Local State'))
    if state is None:
        return None
    profile = state.get('profile')
    cache = profile.get('info_cache') if isinstance(profile, dict) else None
    cache = ({k: v for k, v in cache.items() if isinstance(v, dict) and safe_dir(k) and k not in INTERNAL_PROFILES}
             if isinstance(cache, dict) else {})
    named = sorted(k for k, v in cache.items() if v.get('name') == name)
    agents = named[0] if len(named) == 1 else (AGENTS_DIRECTORY if not named and AGENTS_DIRECTORY in cache else None)
    try:  # the same profiles agents_profile() checks: Local State's and any folder holding Preferences
        on_disk = [d for d in os.listdir(data_dir)
                   if safe_dir(d) and os.path.isfile(os.path.join(data_dir, d, 'Preferences'))]
    except OSError:
        on_disk = []
    rows = []
    for directory in sorted((set(cache) | set(on_disk)) - INTERNAL_PROFILES):
        info = cache.get(directory, {})
        prefs = read_object(os.path.join(data_dir, directory, 'Preferences'))
        secure = read_object(os.path.join(data_dir, directory, 'Secure Preferences'))
        readable = prefs is not None and secure is not None
        rows.append({
            'directory': directory,
            'name': button_name(info),
            'agents': directory == agents,
            'duplicate_name': len(named) > 1 and directory in named,
            'chrome_signed_in': bool(isinstance(info.get('user_name'), str) and info['user_name'].strip()),
            'domains': account_domains(prefs or {}, info),
            'claude': has_claude_extension([prefs, secure]) if readable else None,
        })
    return rows


def main(argv):
    if len(argv) >= 3 and argv[1] == 'record':
        record(argv[2], '--accept' in argv[3:])
    elif len(argv) >= 3 and argv[1] == 'hosts':
        hosts(argv[2])
    elif len(argv) == 2 and argv[1] == 'extension':
        extension()
    elif len(argv) >= 2 and argv[1] == 'cic':
        cic(argv[2:])
    elif len(argv) == 6 and argv[1] == 'agents-profile':
        print('%s|%s' % agents_profile(argv[2], argv[3], argv[4], argv[5].replace(',', ' ').split()))
    elif len(argv) == 4 and argv[1] == 'profiles':
        rows = profiles(argv[2], argv[3])
        if rows is None:
            sys.exit("browser-guard: cannot read Chrome's Local State; quit Chrome and re-run")
        print(json.dumps(rows))
    else:
        sys.exit(__doc__)


if __name__ == '__main__':
    main(sys.argv)
