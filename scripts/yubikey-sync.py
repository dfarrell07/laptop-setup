#!/usr/bin/env python3
"""yubikey-sync (make yubikey-sync): the guided fix for the drift that make yubikey-check shows.

It runs scripts/yubikey-check.py --json, turns the rows that differ into an ordered PLAN (each step: the rows and keys it
fixes, the existing make target that does it, what it asks of you: a PIN, touches, a browser) and, with APPLY=1 in a
terminal, walks that plan one step at a time. It never reads, prints or logs a PIN, a secret or key material: the fix
targets run with your terminal attached and ask for those themselves; this script sees only their exit status and then the
check's answer.

  make yubikey-sync                       # print the plan (no change, no PIN, no touch)
  make yubikey-sync SERIALS="A B"         # name the keys (more than two compare all of them)
  make yubikey-sync APPLY=1               # walk the plan: show a step, ask "run? [y/N/q]", run it, re-check its rows

Each step is one make target, run alone. The first check fixes the set of keys: every re-check is run for exactly those
serials, and a step counts as fixed only when each of its rows reads "yes" for each of its keys in a re-check that is
well formed and names the same keys (a missing cell, a "?" or a changed key set confirms nothing). The walk stops at the
first failure and prints the exact command to retry. The plan is rebuilt after every step, so a row another step fixed is
dropped. A step that must run with exactly one key plugged in says so, asks you to unplug the others, checks with ykman that exactly
that key is plugged in, and only then runs; the others are plugged back in afterwards. A step that opens the vault with age
checks that exactly the named keys are plugged in. A step is never run when a step it depends on was declined or left for
you (make ssh-keys, then make github-ssh-keys, then the signing key steps); make ssh-keys is also held back while its key's
FIDO2 PIN needs a manual fix, and once a make vault-add-key step is left no later one is offered (the target picks the key
itself). make ssh-keys runs with YUBIKEY_SYNC=1 (no GitHub upload offer) and YUBIKEY_SYNC_SERIAL (it refuses any other
card). make github-ssh-keys runs with YUBIKEY_SYNC_ALLOW, built from the same per-file list as the lines shown (file name and key
blob) and refuses any file that list does not name, or whose key changed. A key whose FIDO2 PIN is anything but yes (or unset,
with no key file) keeps make ssh-keys blocked; a blocked PIN needs ykman fido reset, which wipes the key's FIDO2 credentials.
Order: FIDO2 PIN and SSH key
(make ssh-keys), then GitHub (make github-ssh-keys), then the signing key, then recipients (make vault-add-key, make
chrome-bookmarks-keys; health and house are another repository's make add-yubikey, so they are shown for you, never run).
make fleet-sign (two touches, signs files) is run only after you type the row name. make setup-yubikeys (a full re-enrolment
with a new secret; it can print the derived vault password) is only ever shown, never run.

The age plugin signals a running scdaemon or yubikey-agent, so a step that opens the vault or uses the plugin is refused
while one runs (checked after the hardware prompt, just before the run; the check never passes --force-piv): gpgconf --kill
scdaemon (or stop yubikey-agent) yourself, then re-run. This script never signals a process.

Exit status: 0 nothing to do, or every step done and the last re-check found the keys equivalent; 1 steps pending (plan
only), or a step failed, was declined, was blocked or is left for you; 2 could not check (the check's own exit 2 or an
answer that is not well formed: nothing is guessed), or every step is done but the last re-check still has unchecked rows;
3 usage, no keys, a changed key set, or APPLY=1 without a terminal; 130 a step was stopped with Ctrl-C. A step whose re-check exits 2 is "partly confirmed", never
"fixed". A refused step (wrong keys plugged in, busy card) is exit 1. Run the script directly for the exact code: make turns any
failure of its recipe into 2.
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
CHECK = Path(__file__).resolve().parent / 'yubikey-check.py'
# make's own variables and the ones that make it read other files or flags: none may reach a fix target
MAKE_VARS = ('MAKEFLAGS', 'MFLAGS', 'MAKELEVEL', 'MAKEOVERRIDES', 'MAKE_TERMOUT', 'MAKE_TERMERR', 'MAKEFILES', 'GNUMAKEFLAGS')
NO, OK, UNKNOWN = 'NO', 'yes', '?'
STATUSES = {OK, NO, UNKNOWN, 'n/a', 'info'}
KNOWN_ROWS = {'piv-age', 'fido-pin', 'ssh-sk', 'github-auth', 'github-signing', 'git-signers', 'fleet-signer', 'otp-slot2',
              'hardware', 'recipients:laptop-secrets', 'recipients:health', 'recipients:house', 'recipients:chrome-bookmarks'}
# rows the check always emits (recipients:chrome-bookmarks only when its file exists); optional rows are not a problem when every key lacks them
MANDATORY_ROWS = ('piv-age', 'recipients:laptop-secrets', 'recipients:health', 'recipients:house', 'fido-pin', 'ssh-sk',
                  'github-auth', 'github-signing', 'git-signers', 'fleet-signer', 'otp-slot2', 'hardware')
OPTIONAL_ROWS = ('fleet-signer', 'otp-slot2')
SAFE_PATH = re.compile(r'[A-Za-z0-9._/~-]+')
BUSY = ('scdaemon or yubikey-agent is running and the age plugin would signal it: gpgconf --kill scdaemon (or stop '
        'yubikey-agent), then run it again')
# a step is not offered while a step it depends on was declined or is left for you
DEPENDS = {'github-ssh-keys': ('ssh-keys',),
           'vault-add-key': ('vault-add-key',),  # the target picks the key itself: never offer the next while one is left
           'vault-signing-key': ('ssh-keys', 'github-ssh-keys'),
           'ssh-dotfiles': ('ssh-keys', 'github-ssh-keys', 'vault-signing-key')}
MANUAL_KIND = {'fido-pin': 'ssh-keys', 'ssh-sk': 'ssh-keys', 'github-auth': 'github-ssh-keys', 'github-signing': 'github-ssh-keys'}


def load_check():
    spec = importlib.util.spec_from_file_location('yubikey_check', CHECK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Step:
    """One fix: rows and serials it concerns, the argv that runs it (None: shown for you, never run), what it asks of you.

    plug: None (no hardware), 'only' (exactly serials[0] plugged in) or 'all' (exactly the named keys plugged in)."""

    def __init__(self, sid, stage, rows, serials, argv, asks, touches, plug=None, card=False, typed=None,
                 intermediate=False, text='', notes=(), order=0, env=None):
        self.id, self.stage, self.rows, self.serials, self.argv = sid, stage, list(rows), list(serials), argv
        self.pairs = [(row, serial) for row in self.rows for serial in self.serials]
        self.asks, self.touches, self.plug, self.card = asks, touches, plug, card
        self.typed, self.intermediate, self.text, self.notes, self.order = typed, intermediate, text, list(notes), order
        self.env = dict(env or {})  # variables only this step's child gets

    @property
    def command(self):
        return shlex.join(self.argv) if self.argv else self.text

    def describe(self):
        keys = ', '.join(self.serials)
        lines = [f"{', '.join(self.rows)} (key {keys}): {self.command}"]
        if self.argv:
            if self.plug == 'only':
                lines.append(f'  needs exactly key {self.serials[0]} plugged in: unplug the others first, plug them back in afterwards')
            elif self.plug == 'all':
                lines.append('  needs exactly the keys named plugged in (all of them, no others)')
            lines += [f'  {n}' for n in self.notes]
            lines.append(f'  asks: {self.asks}; touches: {self.touches}')
            if self.typed:
                lines.append(f'  never run unprompted: you must type the row name ({self.typed}) to run it')
        else:
            lines += [f'  {n}' for n in self.notes]
            lines.append('  not run here: do it yourself')
        return lines


def pin_remedy(serial, detail, unread=False):
    """What fixes a FIDO2 PIN reading make ssh-keys cannot: change-pin when the PIN only has to be set or changed; for a blocked
    one, a re-insert and a new reading first (a temporary block clears), and fido reset (it wipes the key's FIDO2 credentials)
    only for a block that stays; all three when the reading says nothing."""
    low = (detail or '').lower()
    change = f'ykman --device {serial} fido access change-pin'
    info = f'ykman --device {serial} fido info'
    reinsert = f'remove and re-insert it, then read the PIN again ({info})'
    reset = f'ykman --device {serial} fido reset (it wipes ALL of its FIDO2 credentials; a blocked PIN cannot be changed)'
    if 'blocked' in low or low.startswith('0 attempt'):
        return f'{reinsert}; only a block that stays needs {reset}'
    if unread:
        return f'read it ({info}); if it must be changed: {change}; if it is blocked: {reinsert}, and only a block that stays needs {reset}'
    return change


def ssh_pub_for(check, home, serial):
    """The public key file whose comment is yubikey-<serial>, else None."""
    for path in check.auth_key_files(home):
        if check.ssh_stub(home, serial, [path]):
            return path
    return None


def github_uploads(data, check, home):
    """(lines naming what make github-ssh-keys adds, files it would also add that no named key explains, allowlist entries).

    The script adds EVERY local key file GitHub lacks, not only the named keys' ones. One list of records, one per file the
    step may add, makes the lines shown and the allowlist the script enforces ("BLOB NAME" per entry), so the script can add
    only what the preview names, with the contents it showed. A file no named key explains (or one whose name has a newline)
    goes to the second list and the step is then only shown.

    Python takes the blob with the check's regex over the first line, the script takes that line's second field: they agree on a
    key line, and where they do not (an odd line) the entry does not match and the script refuses the file, which fails safe
    (nothing is added; run make github-ssh-keys yourself)."""
    serials = data['serials']
    records = []  # (file name, key blob, line shown)
    outside = []
    blobs = check.github_blobs('keys')

    def first_blob(path):
        try:
            return check.ssh_blob(check.split_lines(Path(path).read_text().strip())[0])
        except (OSError, ValueError, IndexError):
            return None

    for path in check.auth_key_files(home):
        if not Path(path).is_file():
            continue
        blob = first_blob(path)
        if blobs is not None and blob is not None and blob in blobs:
            continue  # GitHub has it: the script skips it
        holder = next((s for s in serials if check.ssh_stub(home, s, [path])), None)
        if holder is None or blob is None or '\n' in Path(path).name:
            outside.append(str(path))
        else:
            records.append((Path(path).name, blob, f'adds {path} to GitHub as an authentication key (key {holder})'))
    # the signing key goes up too when GitHub lacks it, whichever key holds it
    signing = Path(home) / '.ssh' / 'id_ed25519_sk_signing.pub'
    if signing.is_file():
        blob = first_blob(signing)
        try:
            holder = check.signing_holder(Path(home), check.split_lines(signing.read_text().strip())[0]) if blob else None
        except (OSError, ValueError, IndexError):
            holder = None
        listed = check.github_blobs('ssh_signing_keys')
        if listed is None or blob is None or blob not in listed:
            if holder in serials and blob is not None:
                # GitHub's list may be unreadable (a "?" cell): the script would still try the upload, so say so
                maybe = ' if GitHub lacks it' if listed is None else ''
                records.append((signing.name, blob, f'adds {signing} as a signing key{maybe} (key {holder})'))
            else:
                outside.append(str(signing))
    return ([line for _, _, line in records], outside, [f'{blob} {name}' for name, blob, _ in records])


def build_plan(data, check, home):
    """The ordered steps for the rows that differ in the check's JSON."""
    steps = {}
    serials = data['serials']
    if not all(isinstance(s, str) and s.isascii() and s.isdigit() for s in serials):
        return []

    def add(step):
        have = steps.get(step.id)
        if have is None:
            steps[step.id] = step
            return
        have.pairs.extend(step.pairs)
        have.rows += [r for r in step.rows if r not in have.rows]
        have.serials += [s for s in step.serials if s not in have.serials]

    def cell(row, s):
        return data['rows'].get(row, {}).get(s, {})

    def bad_for(row):
        return [s for s in serials if cell(row, s).get('status') == NO]

    # make vault-add-key picks the key itself: first a key with an age slot whose recipient is not listed, else the first
    # without an age slot, each by lowest serial. The steps follow that order, so the one offered first is the one it picks.
    ranked = sorted(serials, key=int)
    pick = [s for s in ranked if cell('piv-age', s).get('status') == OK and cell('recipients:laptop-secrets', s).get('status') == NO]
    pick += [s for s in ranked if cell('piv-age', s).get('status') == NO]
    for row in data.get('differ', []):
        bad = bad_for(row)
        if not bad:
            continue
        name = row.split(':')[0]
        if row in ('fido-pin', 'ssh-sk'):
            for s in bad:
                detail = cell(row, s).get('detail', '')
                if row == 'fido-pin' and (detail != 'PIN not set' or cell('ssh-sk', s).get('status') != NO):
                    why = ('make ssh-keys skips a key that already has an SSH key file' if detail == 'PIN not set'
                           else 'make ssh-keys cannot unblock or change a PIN')
                    add(Step(('manual', row, s), 10, [row], [s], None, '', '', order=-1,
                             text=f'key {s}: {pin_remedy(s, detail, unread=cell(row, s).get("status") not in (OK, NO))} '
                                  f'({detail or "FIDO2 PIN unusable"}; {why})'))
                    continue
                # make ssh-keys is run only for a PIN that is usable or not set: any other reading of the PIN cell (a "?" for
                # "PIN: Blocked" or an inline "must be changed", ...) keeps it manual, and the ssh-keys step for this key blocked
                pin = cell('fido-pin', s)
                if row == 'ssh-sk' and pin.get('status') != OK and not (pin.get('status') == NO and pin.get('detail') == 'PIN not set'):
                    reading = pin.get('detail') or 'FIDO2 PIN state not read'
                    add(Step(('manual', 'fido-pin', s), 10, ['fido-pin'], [s], None, '', '', order=-1,
                             text=f'key {s}: {pin_remedy(s, pin.get("detail", ""), unread=pin.get("status") not in (OK, NO))} '
                                  f'({reading}; the PIN is not known to be usable or unset, so make ssh-keys is not run for this key)'))
                add(Step(('ssh-keys', s), 10, [row], [s], ['make', 'ssh-keys'],
                         'the key\'s FIDO2 PIN (you choose one of 6 or more characters when none is set)', '1', plug='only',
                         notes=['it loops over keys: press Enter when it asks for one; when it asks for the next, unplug this one and '
                                'press Enter with none inserted',
                                'it makes no GitHub upload offer here (YUBIKEY_SYNC=1): the next step does that, once the file is '
                                'confirmed']))
        elif row in ('github-auth', 'github-signing'):
            lines, outside, allow = github_uploads(data, check, home)
            if outside:
                add(Step(('manual', row, bad[0]), 20, [row], bad, None, '', '',
                         text=f'make github-ssh-keys would also add {", ".join(outside)} (no key named here holds it, not on GitHub): run it '
                              'yourself, or name every key with SERIALS'))
            else:
                add(Step(('github-ssh-keys',), 20, [row], bad, ['make', 'github-ssh-keys'],
                         'no PIN; a browser or device code only when gh needs a wider token scope', '0',
                         notes=['it adds every local key file GitHub lacks, and refuses (adds nothing) any file not listed here, or one '
                                'whose contents changed since:']
                         + ([f'  {line}' for line in lines] or ['  (no key file to add was found)']),
                         env={'YUBIKEY_SYNC_ALLOW': '\n'.join(allow)}))
        elif row == 'git-signers':
            add(Step(('vault-signing-key',), 30, [row], bad, ['make', 'vault-signing-key'],
                     'the PIV PIN of a key that opens the vault', 'up to 2', plug='all', card=True, intermediate=True))
            add(Step(('ssh-dotfiles',), 31, [row], bad, ['make', 'ssh', 'dotfiles'],
                     'the PIV PIN of a key that opens the vault (no sudo)', 'up to 2', plug='all', card=True))
        elif row in ('piv-age', 'recipients:laptop-secrets'):
            for s in bad:
                order = pick.index(s) if s in pick else len(pick)
                add(Step(('vault-add-key', s), 40, [row], [s], ['make', 'vault-add-key'],
                         'the new key\'s PIV PIN (a new key has 123456), and the PIN of an enrolled key that opens the vault', 'up to 2',
                         plug='all', card=True, order=order,
                         notes=['keep every key plugged in: an enrolled key re-encrypts the vault password; it picks the lowest-serial '
                                f'key without a recipient itself (here key {s}) and prints "enrolling {s}" when several are plugged in',
                                'make vault-add-key NOPIN=1 for a spare is yours to run']))
        elif row == 'recipients:chrome-bookmarks':
            for s in bad:
                add(Step(('chrome-bookmarks-keys', s), 50, [row], [s], ['make', 'chrome-bookmarks-keys', f'SERIAL={s}'],
                         'no PIN', '0', plug='all', card=True))
        elif name == 'recipients':
            repo = row.split(':', 1)[1]
            for s in bad:
                add(Step(('manual', row, s), 60, [row], [s], None, '', '',
                         text=f'in your {repo} repository, with only key {s} plugged in: make add-yubikey'))
        elif row == 'fleet-signer':
            for s in bad:
                pub = ssh_pub_for(check, home, s)
                if pub is None:
                    add(Step(('manual', row, s), 70, [row], [s], None, '', '',
                             text=f'no SSH key file for key {s} here: make ssh-keys first, then make fleet-sign KEY=<its .pub>'))
                elif not SAFE_PATH.fullmatch(str(pub)):
                    add(Step(('manual', row, s), 70, [row], [s], None, '', '',
                             text=f'make fleet-sign KEY={shlex.quote(str(pub))} (the path has characters this script will not pass '
                                  'to make)'))
                else:
                    add(Step(('fleet-sign', s), 70, [row], [s], ['make', 'fleet-sign', f'KEY={pub}'],
                             'the key\'s PIN', '2', plug='all', typed=row))
        elif row == 'otp-slot2':
            add(Step(('manual', row, bad[0]), 80, [row], bad, None, '', '',
                     text='make setup-yubikeys (a full re-enrolment with a new secret; with one key programmed it prints the derived '
                          'vault password: only if the older HMAC helper is still used)'))
        else:
            add(Step(('manual', row, bad[0]), 90, [row], bad, None, '', '', text=check.fix_for(row) or f'fix {row} by hand'))
    for sid, step in steps.items():
        if sid[0] == 'ssh-keys' and ('manual', 'fido-pin', sid[1]) in steps:
            step.notes.append(f'blocked until the FIDO2 PIN of key {sid[1]} is usable (the manual step above)')
    return sorted(steps.values(), key=lambda st: (st.stage, st.order, st.serials))


def problem_with(data, code):
    """Why the check's JSON cannot be trusted, else None: shape, serials, known rows, statuses, and an exit code that matches."""
    if not isinstance(data, dict):
        return 'the answer is not an object'
    serials, rows = data.get('serials'), data.get('rows')
    if (not isinstance(serials, list) or len(serials) < 2 or len(set(map(str, serials))) != len(serials)
            or not all(isinstance(s, str) and s.isascii() and s.isdigit() for s in serials)):
        return 'serials are not two or more different digit strings'
    if not isinstance(rows, dict) or not rows:
        return 'rows are missing'
    for row, per_key in rows.items():
        if row not in KNOWN_ROWS:
            return f'unknown row {row[:40]!r}'
        if not isinstance(per_key, dict) or set(per_key) != set(serials):
            return f'row {row} does not answer for exactly the keys'
        for one in per_key.values():
            if (not isinstance(one, dict) or not isinstance(one.get('status'), str) or one['status'] not in STATUSES
                    or not isinstance(one.get('detail', ''), str)):
                return f'row {row} has a cell that is not well formed'

    absent = [r for r in MANDATORY_ROWS if r not in rows]
    if absent:
        return f'row(s) missing: {", ".join(absent)}'
    problems, unchecked = derive(rows, serials)
    for key, want in (('differ', problems), ('unchecked', unchecked)):
        listed = data.get(key)
        if not isinstance(listed, list) or any(not isinstance(r, str) for r in listed) or sorted(listed) != sorted(want):
            return f'{key} does not match the rows'
    expected = 1 if problems else (2 if unchecked else 0)
    if code != expected:
        return f'exit status {code} does not match the answer (it says {expected})'
    return None


def derive(rows, serials):
    """(rows with a problem, rows not checked), by the check's own rules (yubikey-check.py compare): a required row is a
    problem when any key is NO; an optional one only when the keys disagree; a ? makes a row unchecked; hardware is skipped."""
    problems, unchecked = [], []
    for row, per_key in rows.items():
        if row == 'hardware':
            continue
        states = [per_key[s]['status'] for s in serials]
        if UNKNOWN in states:
            unchecked.append(row)
        missing = states.count(NO)
        known = missing + states.count(OK)
        if not missing:
            continue
        if row in OPTIONAL_ROWS:
            if missing < known:
                problems.append(row)
        else:
            problems.append(row)
    return problems, unchecked


def make_runner(argv, extra=None):
    """Run a fix target with this terminal attached; its exit status is all this script sees. extra: variables for the child."""
    env = {k: v for k, v in os.environ.items() if k not in MAKE_VARS}
    env.update(extra or {})
    # Ctrl-C reaches the whole foreground group, the child's own handlers included. Python would raise KeyboardInterrupt here
    # and kill the child after a short wait, orphaning a script that is dropping a token scope in its INT handler into a
    # background group where it can no longer use the terminal. So this process lets the child finish and take its status. A
    # handler (not SIG_IGN, which the child would inherit and could not trap) is reset to the default in the child.
    unset = object()  # signal.signal returns None for a handler set from C: only "never changed" is a sentinel
    previous = unset
    try:
        previous = signal.signal(signal.SIGINT, lambda *_: None)
    except ValueError:  # not the main thread: nothing to change
        pass
    try:
        rc = subprocess.run(argv, cwd=ROOT, env=env).returncode
        # a child that died of a signal is -N here (make re-raises SIGINT on itself after its recipe's handler ran): 128+N, as a shell
        return 128 - rc if rc < 0 else rc
    except OSError as err:
        print(f'ERROR: cannot run {argv[0]}: {err.strerror or err}', file=sys.stderr)
        return 127
    finally:
        if previous is not unset:
            signal.signal(signal.SIGINT, previous if previous is not None else signal.default_int_handler)


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        print(f'ERROR: {message}', file=sys.stderr)
        sys.exit(3)


class Sync:
    def __init__(self, args, runner=make_runner, ask=None, tty=None, out=print, check=None):
        self.args, self.runner, self.out = args, runner, out
        self.ask = ask or self.read_line
        self.tty = tty if tty is not None else (lambda: sys.stdin.isatty() and sys.stdout.isatty())
        self.check = check or load_check()
        self.home = Path(args.home)
        self.pinned = list(args.serials)

    @staticmethod
    def read_line(prompt):
        try:
            return input(prompt)
        except EOFError:
            return 'q'

    def run_check(self, pinned=None):
        """(exit code, parsed JSON or None). 0 and 1 carry a validated answer, 2 carries one too when only unchecked rows are
        left, else none: 2 is an unreadable or inconsistent answer (nothing guessed), 3 is usage or a key set that is not the
        one asked about (a missing or changed key is never "fixed")."""
        want = list(pinned) if pinned is not None else list(self.args.serials)
        argv = [sys.executable, '-I', str(CHECK), '--json', '--home', self.args.home]
        if self.args.config:
            argv += ['--config', self.args.config]
        if self.args.otp:
            argv.append('--otp')
        try:
            done = subprocess.run(argv + want, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=600)
        except (OSError, subprocess.TimeoutExpired) as err:
            print(f'ERROR: the check did not run: {type(err).__name__}', file=sys.stderr)
            return 2, None
        if done.returncode == 3:
            sys.stderr.write(done.stderr)
            return 3, None
        try:
            data = json.loads(done.stdout) if done.stdout.strip() else None
        except ValueError:
            data = None
        reason = 'the check gave no readable answer' if data is None else problem_with(data, done.returncode)
        if done.returncode not in (0, 1, 2) and reason is None:
            reason = f'the check exited {done.returncode}'
        if reason:
            sys.stderr.write(done.stderr)
            print(f'ERROR: {reason}; nothing is guessed', file=sys.stderr)
            return 2, None
        if want and data['serials'] != want:
            print(f'ERROR: the check answered for keys {" ".join(data["serials"])}, not {" ".join(want)}; nothing is confirmed',
                  file=sys.stderr)
            return 3, None
        return done.returncode, data

    def retry_hint(self):
        serials = f' SERIALS="{" ".join(self.pinned)}"' if self.pinned else ''
        return f'make yubikey-sync{serials} APPLY=1'

    def unchecked_note(self, data):
        if data and data.get('unchecked'):
            self.out(f'not checked (a tool is missing, busy or not signed in): {", ".join(data["unchecked"])}')

    def show_plan(self, plan, data):
        self.out(f'yubikey-sync: keys {" ".join(data["serials"])}: {len(plan)} step(s) to close the differences')
        touches = 0
        for number, step in enumerate(plan, 1):
            lines = step.describe()
            self.out(f'{number}. {lines[0]}')
            for line in lines[1:]:
                self.out(line)
            touches += int(step.touches) if step.touches.isdigit() else 0
        self.out(f'touches counted above: {touches} (steps marked "up to" or "several" may ask more; counts are read from the '
                 'scripts, not measured); each step asks for its own.')

    def report_unusable(self, code, data):
        if code == 3:
            self.out('yubikey-sync: the check could not run, or answered for other keys (usage: fewer than two keys, a key not '
                     'plugged in, ykman missing); see its message above. Nothing is guessed.')
            return 3
        self.out('yubikey-sync: nothing could be checked well enough to plan a fix (the check exited 2 or its answer was not '
                 'well formed). Nothing is guessed.')
        self.unchecked_note(data)
        return 2

    def run(self):
        if self.args.apply and not self.tty():
            print('ERROR: APPLY=1 needs a terminal: the fix targets ask for PINs and touches. Run it yourself in a terminal.',
                  file=sys.stderr)
            return 3
        code, data = self.run_check()
        if data is None:
            return self.report_unusable(code, data)
        self.pinned = list(data['serials'])
        plan = build_plan(data, self.check, self.home)
        if not plan:
            if code == 0:
                self.out('yubikey-sync: nothing to do: the keys are equivalent.')
                return 0
            if code == 2:
                self.out('yubikey-sync: no difference found, but some rows could not be checked, so the keys are not confirmed '
                         'equivalent.')
                self.unchecked_note(data)
                return 2
            self.out('yubikey-sync: the check reports a difference this script has no step for; nothing is guessed. '
                     'Run make yubikey-check.')
            return 2
        self.show_plan(plan, data)
        self.unchecked_note(data)
        if not self.args.apply:
            self.out(f'\nPlan only: nothing was run. Walk it with: {self.retry_hint()}')
            return 1
        return self.walk(data, code)

    def blocked(self, step, left):
        """Why a step must not run now: a step it depends on was declined or is left for you."""
        need = DEPENDS.get(step.id[0], ())
        for other in left:
            kind = other.id[0] if other.id[0] != 'manual' else MANUAL_KIND.get(other.rows[0])
            if kind in need:
                return f'{other.command} was not done, and this step depends on it'
            # make ssh-keys must not run for a key whose FIDO2 PIN is blocked or must be changed first
            if step.id[0] == 'ssh-keys' and other.id == ('manual', 'fido-pin', step.id[1]):
                return f'the FIDO2 PIN of key {step.id[1]} is not usable yet ({other.command})'
        return None

    def hardware_refusal(self, step):
        """Why the plugged-in keys are not the ones this step needs, else None. Asked of ykman just before the run."""
        if step.plug is None:
            return None
        plugged = self.check.plugged_serials()
        if plugged is None:
            return 'ykman could not list the plugged-in keys'
        want = [step.serials[0]] if step.plug == 'only' else self.pinned
        if sorted(plugged, key=int) != sorted(want, key=int):
            return f'plugged in: {" ".join(plugged) or "none"}; this step needs exactly: {" ".join(want)}'
        return None

    def walk(self, data, code):
        skipped, done = set(), set()
        left = []
        last = code
        while True:
            plan = [s for s in build_plan(data, self.check, self.home) if s.id not in skipped and s.id not in done]
            if not plan:
                break
            step = plan[0]
            self.out('')
            self.out(f'Step: {step.describe()[0]}')
            for line in step.describe()[1:]:
                self.out(line)
            if step.argv is None:
                left.append(step)
                skipped.add(step.id)
                continue
            why = self.blocked(step, left)
            if why:
                self.out(f'  blocked: {why}')
                left.append(step)
                skipped.add(step.id)
                continue
            if step.typed:
                go = self.ask(f'type the row name to run it ({step.typed}), or press Enter to skip: ').strip() == step.typed
                if not go:
                    skipped.add(step.id)
                    left.append(step)
                    continue
            else:
                answer = self.ask('run? [y/N/q] ').strip().lower()
                if answer == 'q':
                    self.out(f'stopped: nothing further was run. Resume with: {self.retry_hint()}')
                    return 1
                if answer != 'y':
                    skipped.add(step.id)
                    left.append(step)
                    continue
            if step.plug == 'only':
                if self.ask(f'Unplug every key but {step.serials[0]}, then press Enter (q to quit): ').strip().lower() == 'q':
                    self.out(f'stopped. Plug the other key(s) back in. Resume with: {self.retry_hint()}')
                    return 1
            # the hardware is checked after its prompt and just before the run: nothing between them can change it
            refusal = self.hardware_refusal(step)
            if refusal:
                self.out(f'refused: {refusal}. Plug the keys as asked and resume with: {self.retry_hint()}')
                return 1
            if step.card and self.check.agents_running():
                self.out(f'refused: {BUSY}')
                return 1
            # the child learns it runs under make yubikey-sync (no GitHub offer) and which key it was approved for
            extra = {'YUBIKEY_SYNC': '1'}
            if step.id[0] in ('ssh-keys', 'vault-add-key'):
                extra['YUBIKEY_SYNC_SERIAL'] = step.serials[0]
            extra.update(step.env)
            rc = self.runner(step.argv, extra)
            if rc == 130:  # Ctrl-C: the step's own handler ran; stop here, with no prompt that could be answered by accident
                self.out(f'interrupted: {step.command} was stopped and nothing further was run. '
                         + ('Plug the other key(s) back in. ' if step.plug == 'only' else '')
                         + f'Resume with: {self.retry_hint()}')
                return 130
            if step.plug == 'only':
                self.ask('Plug the other key(s) back in, then press Enter: ')
            if rc != 0:
                self.out(f'FAILED: {step.command} exited {rc}. Fix the cause and retry: {step.command} '
                         f'(or {self.retry_hint()}).')
                return 1
            code, data = self.run_check(self.pinned)
            if data is None:
                self.out(f'ran {step.command}, but the re-check could not run, or answered for other keys, so nothing is '
                         f'confirmed. Re-run: {self.retry_hint()}')
                return self.report_unusable(code, data)
            last = code
            if step.intermediate:
                done.add(step.id)
                self.out(f'done: {step.command} (its rows are fixed by the next step)')
                continue
            still, unread = [], []
            for row, serial in step.pairs:
                one = data['rows'].get(row, {}).get(serial)
                if one is None or one['status'] != OK:
                    text = f'{row} key {serial}: ' + ('no answer' if one is None else f'{one["status"]} {one["detail"]}'.rstrip())
                    (unread if one is not None and one['status'] == UNKNOWN else still).append(text)
            if unread and not still:
                # the cell could not be read (GitHub or ykman did not answer): that is not a failed fix, and it confirms nothing
                self.out(f'could not be confirmed after {step.command}:')
                for line in unread:
                    self.out(f'  {line}')
                self.out(f'Stopped: the re-check could not read this row. Run make yubikey-check, then retry if needed: {self.retry_hint()}.')
                return 2
            still += unread
            if still:
                self.out(f'not confirmed after {step.command}:')
                for line in still:
                    self.out(f'  {line}')
                self.out(f'Stopped. Fix the cause and retry: {step.command} (or {self.retry_hint()}).')
                return 1
            if code == 2:
                self.out(f'partly confirmed: {", ".join(step.rows)} (key {", ".join(step.serials)}) read yes; other rows could '
                         'not be checked, so nothing is confirmed equivalent')
            else:
                self.out(f'fixed: {", ".join(step.rows)} (key {", ".join(step.serials)})')
        self.out('')
        if left:
            self.out('Left for you (not run):')
            for step in left:
                self.out(f'  {step.rows[0]} (key {", ".join(step.serials)}): {step.command}')
            return 1
        if last == 0:
            self.out('yubikey-sync: every step is done: the keys are equivalent.')
            return 0
        if last == 2:
            self.unchecked_note(data)
            self.out('yubikey-sync: every step is done, but some rows could not be checked, so the keys are not confirmed '
                     'equivalent.')
            return 2
        self.out('yubikey-sync: every step is done, but the last re-check still shows differences. Run make yubikey-check.')
        return 1


def parse(argv=None):
    ap = Parser(description='Guided fix for the differences make yubikey-check shows.')
    ap.add_argument('serials', nargs='*', help='serials to compare (default: the keys plugged in)')
    ap.add_argument('--apply', action='store_true', help='walk the plan in a terminal (default: print it only)')
    ap.add_argument('--otp', action='store_true', help='also read OTP slot 2 on macOS (passed to the check)')
    ap.add_argument('--home', default=str(Path.home()), help=argparse.SUPPRESS)
    ap.add_argument('--config', default=os.environ.get('LAPTOP_SETUP_CONFIG'), help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if any(not (s.isascii() and s.isdigit()) for s in args.serials):
        ap.error('serials are digits only')
    return args


def main(argv=None):
    args = parse(argv)
    try:
        return Sync(args).run()
    except KeyboardInterrupt:
        print('\ninterrupted: nothing further was run', file=sys.stderr)
        return 1
    except Exception as err:  # never a traceback and never exit 1 (which means steps pending)
        print(f'ERROR: {type(err).__name__}: {err}', file=sys.stderr)
        return 3


if __name__ == '__main__':
    sys.exit(main())
