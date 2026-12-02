"""Set "When the shell exits" in Terminal.app's default and startup profiles (macOS).

Usage: terminal_profiles.py ACTION [--check]   ACTION: 0 close the window, 1 close if the shell exited cleanly,
                                               2 don't close the window

Reads com.apple.Terminal with `defaults export`, sets shellExitAction in the profiles named by Default Window Settings
and Startup Window Settings, and writes the domain back with `defaults import` (through cfprefsd, so a running
Terminal sees it; new windows use it). A profile Terminal has not saved yet (it keeps built-in profiles in the app
until one is used or edited) is reported, not created. Prints one JSON line: changed and missing profile names.
"""
import json
import os
import plistlib
import subprocess
import sys

DEFAULTS = os.environ.get('LAPTOP_SETUP_DEFAULTS', '/usr/bin/defaults')  # tests point this at a stub
DOMAIN = 'com.apple.Terminal'


def main():
    action, check = int(sys.argv[1]), '--check' in sys.argv[2:]
    if action not in (0, 1, 2):
        raise SystemExit('ACTION must be 0, 1 or 2')
    raw = subprocess.run([DEFAULTS, 'export', DOMAIN, '-'], capture_output=True, check=True).stdout
    prefs = plistlib.loads(raw) if raw.strip() else {}
    settings = prefs.get('Window Settings')
    settings = settings if isinstance(settings, dict) else {}
    names = sorted({n for n in (prefs.get('Default Window Settings'), prefs.get('Startup Window Settings'))
                    if isinstance(n, str)})
    changed = [n for n in names if isinstance(settings.get(n), dict) and settings[n].get('shellExitAction') != action]
    missing = [n for n in names if not isinstance(settings.get(n), dict)]
    if changed and not check:
        for name in changed:
            settings[name]['shellExitAction'] = action
        subprocess.run([DEFAULTS, 'import', DOMAIN, '-'], input=plistlib.dumps(prefs, fmt=plistlib.FMT_BINARY),
                       capture_output=True, check=True)
    print(json.dumps({'changed': changed, 'missing': missing}))


if __name__ == '__main__':
    main()
