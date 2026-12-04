#!/usr/bin/env python3
"""make chrome-agents-setup: get the agents' Chrome profile ready for Claude in Chrome (docs/chrome.md).

Does what needs no person: installs Claude Code's native messaging host for the Claude home in the rendered settings
(by starting `claude --chrome` in a detached tmux server until the host's manifest appears, then ending it), reads
each Chrome profile's state (directory, display name, whether Chrome is signed in, signed-in account domains, whether
Claude in Chrome is installed; never an address), then opens only the pages still needed and prints the clicks left,
naming each window by the name Chrome shows on its profile button. Re-run it after the clicks; it ends with "ready"
and the one-line Gmail check, or lists what is still missing.

Reads ~/.config/laptop-setup/agents-chrome.json, written by the agents chunk (roles/claude/tasks/chrome_agents.yml).
NOOPEN=1 (--no-open) prints the pages instead of opening them; so does a Linux session with no display.
"""
import importlib.util
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GUARD_PATH = ROOT / 'roles/claude/files/browser-guard.py'
SETTINGS = Path.home() / '.config/laptop-setup/agents-chrome.json'
SIGN_IN = 'https://accounts.google.com/'
STORE = 'https://chromewebstore.google.com/detail/fcoeoabgfenejglbffodgkkbkcdhcgfn'
HOST_WAIT = int(os.environ.get('CHROME_AGENTS_SETUP_HOST_WAIT', '60'))
TMUX_SOCKET = 'chrome-agents-setup'


def load_guard():
    spec = importlib.util.spec_from_file_location('browser_guard', GUARD_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = load_guard()


def fail(message):
    print('chrome-agents-setup: ' + message, file=sys.stderr)
    sys.exit(1)


def load_settings():
    try:
        data = json.loads(SETTINGS.read_text(encoding='utf-8'))
    except FileNotFoundError:
        fail('%s is missing: run make apply CHUNK=agents NOSUDO=1 first' % SETTINGS)
    except (OSError, ValueError) as err:
        fail('cannot read %s (%s)' % (SETTINGS, type(err).__name__))
    ok = (isinstance(data, dict) and isinstance(data.get('profile_name'), str) and data['profile_name'].strip()
          and data.get('context') in ('work', 'personal') and isinstance(data.get('work_domains'), list)
          and all(isinstance(d, str) for d in data['work_domains']) and isinstance(data.get('claude_home'), str)
          and isinstance(data.get('launcher'), str))
    if not ok:
        fail('%s is not what the agents chunk writes: re-run make apply CHUNK=agents NOSUDO=1' % SETTINGS)
    return data


def data_dir():
    if sys.platform == 'darwin':
        return Path.home() / 'Library/Application Support/Google/Chrome'
    return Path.home() / '.config/google-chrome'


def chrome_installed():
    if sys.platform == 'darwin':
        return Path('/Applications/Google Chrome.app').is_dir() or (Path.home() / 'Applications/Google Chrome.app').is_dir()
    return bool(shutil.which('google-chrome') or shutil.which('google-chrome-stable'))


def can_open(no_open):
    if no_open:
        return False
    return sys.platform == 'darwin' or bool(os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'))


# --- native messaging host ---
def host_manifest():
    return data_dir() / 'NativeMessagingHosts' / guard.CLAUDE_HOST


def host_ready(claude_home):
    """Claude Code's host is installed for claude_home: its manifest passes the chrome-native-hosts check and names
    that home's chrome-native-host."""
    manifest = host_manifest()
    if not manifest.is_file() or not guard.claude_host(str(manifest)):
        return False
    try:
        target = json.loads(manifest.read_text(encoding='utf-8')).get('path')
    except (OSError, ValueError):
        return False
    want = os.path.join(claude_home, 'chrome', 'chrome-native-host')
    return isinstance(target, str) and (os.path.normpath(target) == os.path.normpath(want)
                                        or os.path.realpath(target) == os.path.realpath(want))


def install_host(claude_home):
    """Start `claude --chrome` in claude_home, detached, until it writes its native host, then end it. It writes the
    host at start, before any prompt, so nothing is answered and no turn is sent. Returns an error or None."""
    claude, tmux = shutil.which('claude'), shutil.which('tmux')
    if not claude or not tmux:
        return 'needs %s on PATH' % ' and '.join(n for n, p in (('claude', claude), ('tmux', tmux)) if not p)
    env = {k: v for k, v in os.environ.items() if not k.startswith(('TMUX', 'CLAUDE_CODE_', 'ANTHROPIC_'))
           and k not in ('CLAUDE_CONFIG_DIR', 'CLAUDECODE')}
    command = ['env', 'CLAUDE_CONFIG_DIR=' + claude_home, 'CLAUDE_CODE_USE_VERTEX=0', claude, '--chrome']
    # a run killed mid-install leaves its server (and claude) behind: end it first
    subprocess.run([tmux, '-L', TMUX_SOCKET, 'kill-server'], env=env, capture_output=True)
    start = subprocess.run([tmux, '-L', TMUX_SOCKET, 'new-session', '-d', '-s', 'host', '-x', '200', '-y', '50',
                            '-c', str(Path.home()), shlex.join(command)],
                           env=env, capture_output=True, text=True)
    if start.returncode != 0:
        return 'tmux could not start claude (%s)' % (start.stderr.strip() or start.returncode)
    try:
        deadline = time.monotonic() + HOST_WAIT
        while time.monotonic() < deadline:
            if host_ready(claude_home):
                return None
            time.sleep(1)
        return 'claude --chrome did not write its native host within %d s' % HOST_WAIT
    finally:
        subprocess.run([tmux, '-L', TMUX_SOCKET, 'kill-server'], env=env, capture_output=True)


# --- opening pages ---
def open_agents(urls):
    opener = shutil.which('chrome-agents') or str(Path.home() / '.local/bin/chrome-agents')
    subprocess.Popen([opener] + urls, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def open_profile(directory, urls):
    if sys.platform == 'darwin':
        argv = [shutil.which('open') or 'open', '-na', 'Google Chrome', '--args']
    else:
        argv = [shutil.which('google-chrome') or shutil.which('google-chrome-stable') or 'google-chrome']
    subprocess.Popen(argv + ['--profile-directory=' + directory] + urls, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


# --- report ---
def annotate(rows):
    """Profiles whose buttons show the same name (two profiles signed in to one account both show its name) also get
    their folder, so each step still names one window."""
    names = [r['name'] for r in rows if r['name']]
    for row in rows:
        row['same_name'] = bool(row['name']) and names.count(row['name']) > 1
    return rows


def label(row):
    """How the owner finds a profile's window: the name on Chrome's profile button."""
    if row['name'] and row.get('same_name'):
        return '"%s" (folder %s; another profile shows the same name)' % (
            row['name'], row['directory'] if guard.SHOWN_DIRECTORY.fullmatch(row['directory']) else 'other')
    if row['name']:
        return '"%s"' % row['name']
    if guard.SHOWN_DIRECTORY.fullmatch(row['directory']):
        return 'an unnamed profile (folder %s)' % row['directory']
    return 'an unnamed profile'


def describe(row, domains):
    accounts = row['domains']
    work = [d for d in accounts if guard.in_domains(d, domains)]
    signed = ('signed in to Chrome' if row['chrome_signed_in'] else 'not signed in to Chrome')
    parts = ['%-9s %-22s %s' % (row['directory'] if guard.SHOWN_DIRECTORY.fullmatch(row['directory']) else '(other)',
                                label(row), signed)]
    parts.append('%d Google account(s)%s' % (len(accounts), ' [%s]' % ', '.join(sorted(set(accounts))) if accounts else ''))
    if work:
        parts.append('%d work' % len(work))
    parts.append({True: 'Claude in Chrome', False: 'no Claude in Chrome', None: 'extensions unreadable'}[row['claude']])
    return ' · '.join(parts) + ('   <- the agents profile' if row['agents'] else '')


def work_domains(settings):
    """The work domains as agents_profile() reads them: lowercased, without a leading @."""
    return sorted({d.strip().lower().lstrip('@') for d in settings['work_domains'] if d.strip()})


def plan(rows, settings):
    """(steps, agents_urls, other_opens): the clicks left, as numbered text, and the pages to open."""
    name, context = settings['profile_name'], settings['context']
    domains = work_domains(settings)
    agents = next((r for r in rows if r['agents']), None)
    steps, agents_urls, other_opens = [], [], []
    if any(r['duplicate_name'] for r in rows):
        dupes = ', '.join(r['directory'] for r in rows if r['duplicate_name'])
        return (['Two or more profiles are named "%s" (%s). In Chrome, click the profile button (round icon at the top '
                 'right, left of the three-dot menu) > the pencil next to the name, and rename all but one; then '
                 're-run make chrome-agents-setup.' % (name, dupes)], [], [])
    unreadable = [r for r in rows if r['claude'] is None]
    if unreadable:
        # what an unreadable profile holds is unknown, and Chrome must be quit: open nothing, ask only that
        return (['Chrome\'s settings could not be read in %s: quit Chrome (Cmd-Q on macOS) and re-run make '
                 'chrome-agents-setup.' % ', '.join(label(r) for r in unreadable)], [], [])
    button = ('its profile button (round icon at the top right, left of the three-dot menu) shows %s when you click '
              'it%s' % (label(agents) if agents else '"Person N" or "Your Chrome"',
                        ', and your Google name once you sign in' if agents is None or not agents['domains'] else ''))
    where = 'the agents profile\'s window: ' + button
    # for a step whose page this run opens in the agents profile
    opened = 'the agents profile\'s window, the newest Chrome window (opened now): ' + button
    if agents is None and any(r['directory'] != 'Default' for r in rows):
        # one of them may be a profile the owner made for agents: ask before chrome-agents makes another
        return (['No profile is named "%s", and Chrome has other profiles besides Default (%s). If one of them is meant '
                 'for agents, open it, click its profile button (round icon at the top right) > the pencil next to the '
                 'name, rename it to "%s" and re-run make chrome-agents-setup. If none is, run chrome-agents to make '
                 'a new one, then re-run make chrome-agents-setup.'
                 % (name, ', '.join(label(r) for r in rows if r['directory'] != 'Default'), name)], [], [])
    if agents is None:
        agents_urls += [SIGN_IN, STORE]
        steps.append('A new Chrome window opens in a new profile: that is the agents profile (renaming it to "%s" is '
                     'optional). Do the next steps there.' % name)
    account_kind = 'your personal Google account' if context == 'personal' else 'your work Google account'
    same_account = ('If Chrome says the account is already used in another profile, or offers to switch to it, click '
                    'Cancel and stay in this window; the account only needs to be signed in on google.com pages.')
    work_here = agents is not None and any(guard.in_domains(d, domains) for d in agents['domains'])
    if agents is None or not agents['domains']:
        if agents is not None:
            agents_urls.append(SIGN_IN)
        steps.append('Sign in, in %s: on the "Sign in - Google Accounts" tab, sign in with %s%s. If Chrome then asks '
                     '"Turn on sync?", click "No thanks" (sync stays off). %s'
                     % (opened, account_kind, ' only, never a work account' if context == 'personal' else '',
                        same_account))
    elif context == 'personal' and work_here:
        steps.append('Sign out the work account, in %s: click the account picture on any google.com page > "Sign '
                     'out of all accounts"%s, then sign back in with your personal account only.'
                     % (where, '; and, since Chrome itself is signed in, the profile button > "Sign out"'
                        if agents['chrome_signed_in'] else ''))
    elif context == 'work' and not work_here:
        agents_urls.append(SIGN_IN)
        steps.append('Sign in to your work Google account too, in %s, on the "Sign in - Google Accounts" tab. %s'
                     % (opened, same_account))
    if agents is None or agents['claude'] is False:
        agents_urls.append(STORE)
        steps.append('Install Claude in Chrome, in %s: on the "Claude - Chrome Web Store" tab click "Add to Chrome", '
                     'then "Add extension". Click the puzzle-piece icon in the toolbar > the pin next to Claude. Click '
                     'the Claude icon and sign in with the Claude account %s uses.' % (opened, settings['launcher']))
    window_steps = bool(agents_urls)  # the agents profile's own pages open on this run
    others = [r for r in rows if not r['agents'] and r['claude']]
    # One window at a time: a removal page opens only on a run that opens nothing else, one profile per run, so the
    # newest Chrome window is always the one the steps are about.
    if others and not window_steps:
        row, others = others[0], others[1:]
        other_opens.append((row['directory'], [STORE]))
        steps.append('Remove Claude in Chrome from the profile %s, in the Chrome window this command opens (the newest '
                     'one, %s): on its "Claude - Chrome Web Store" tab click "Remove from Chrome", then "Remove". Its '
                     'own sign-ins stay as they are.'
                     % (label(row), 'signed in' if row['chrome_signed_in'] else 'not signed in'))
    if others:
        steps.append('Then re-run make chrome-agents-setup: it opens the page to remove Claude in Chrome from %s next. '
                     'Do not remove it anywhere before that.' % ', '.join(label(r) for r in others))
    return steps, list(dict.fromkeys(agents_urls)), other_opens


def main(argv):
    no_open = '--no-open' in argv or os.environ.get('NOOPEN') == '1'
    settings = load_settings()
    if not chrome_installed():
        fail('Google Chrome is not installed')
    claude_home = os.path.expanduser(settings['claude_home'])
    if settings['context'] == 'work' and not [d for d in settings['work_domains'] if d.strip()]:
        fail('a work agents profile needs agents_chrome_work_domains: set it in config.yml, then make apply '
             'CHUNK=agents NOSUDO=1 (docs/chrome.md)')

    host_step = None
    if host_ready(claude_home):
        print('Claude Code native host for Chrome: installed')
    else:
        error = install_host(claude_home)
        if error:
            host_step = ('Claude Code\'s native host for Chrome is not installed (%s): run %s --chrome once, /exit, '
                         'then re-run make chrome-agents-setup.' % (error, settings['launcher']))
            print('Claude Code native host for Chrome: NOT installed')
        else:
            print('Claude Code native host for Chrome: installed now (if Claude in Chrome was already installed and '
                  'Chrome is running, quit Chrome once, Cmd-Q on macOS, so the extension finds it)')

    rows = guard.profiles(str(data_dir()), settings['profile_name'])
    if rows is None:
        fail("cannot read Chrome's Local State; quit Chrome and re-run")
    annotate(rows)
    domains = work_domains(settings)
    print('\nChrome profiles (the name is what Chrome shows on the profile button, top right):')
    for row in rows:
        print('  ' + describe(row, domains))
    if not rows:
        print('  none yet')

    steps, agents_urls, other_opens = plan(rows, settings)
    if host_step:
        steps.append(host_step)
    if not steps:
        print('\nAgents profile ready: signed in, Claude in Chrome there and nowhere else.')
        print('Gmail check (approve with "Allow this action" only, then revoke the site in the extension):')
        print('  %s --chrome "Open https://mail.google.com/ in a new tab and tell me the page title."'
              % settings['launcher'])
        print('Then: make verify CHUNK=agents')
        return 0

    opening = can_open(no_open)
    if opening:
        if agents_urls:
            open_agents(agents_urls)
        for directory, urls in other_opens:  # plan() opens at most one window per run
            open_profile(directory, urls)
    pages = bool(agents_urls or other_opens)
    print('\n%s, then re-run make chrome-agents-setup:' % ('Do these steps' if not pages else
                                                        'Opened the pages below; do these clicks' if opening
                                                        else 'Open these pages and do these clicks'))
    if not opening:
        if agents_urls:
            print('  chrome-agents ' + ' '.join(agents_urls))
        for directory, urls in other_opens:
            row = next(r for r in rows if r['directory'] == directory)
            print('  in the profile %s: %s' % (label(row), ' '.join(urls)))
    for number, step in enumerate(steps, 1):
        print('%d. %s' % (number, step))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
