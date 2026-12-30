#!/usr/bin/env python3
"""yubikey-check (make yubikey-check): are the plugged-in YubiKeys equivalent?

Reads each key and the records that name it, prints one row per thing a key is used for, and says where the keys differ and
which existing command fixes that row. It changes nothing and asks for no PIN or touch (it never opens a vault). It sends no
signal itself, but age-plugin-yubikey does: on a card sharing violation it signals a running scdaemon (SIGINT) or yubikey-agent
(SIGHUP). So the plugin is not run while either process is running: the age rows are then "?" (gpgconf --kill scdaemon, or
stop yubikey-agent, then re-run), unless --force-piv.

  make yubikey-check                    # exactly two keys plugged in
  make yubikey-check SERIALS="A B"      # name them (more than two compare all of them)
  scripts/yubikey-check.py --json       # the same, as JSON (the guided fix reads this)
  scripts/yubikey-check.py --otp        # also read OTP slot 2 on macOS (it can trigger an Input Monitoring prompt)
  scripts/yubikey-check.py --force-piv  # run the age plugin even while scdaemon or yubikey-agent runs (it signals them)

Exit status: 0 equivalent, 1 a problem (a required row is NO on some or all keys, or an optional row differs), 2 a row could not
be checked and there is no problem, 3 usage or no keys. Run the script directly for the exact code: make turns any failure of
its recipe into 2.

Statuses: yes, NO, ? (not checked), n/a (does not apply to that key), info.

Rows (a missing tool or login makes a row "?", never a failure):
  piv-age         an age-plugin-yubikey (PIV) recipient on the key (one probe; "?" when the card is busy or an agent runs)
  recipients:X    that recipient is listed in the recipients file of laptop-secrets (the vault's own checkout), health and
                  house (always shown; "?" when the file is not found, is ambiguous or has a line it does not understand), and
                  chrome-bookmarks when its file exists
  fido-pin        a usable FIDO2 PIN is set (ssh-keys needs it)
  ssh-sk          this machine has the key's SSH authentication key file (id_ed25519_sk.pub or id_ed25519_sk_backup*.pub,
                  comment yubikey-<serial>)
  github-auth     that SSH key is on GitHub as an authentication key
  github-signing  the vault's one signing key (id_ed25519_sk_signing.pub) is on GitHub as a signing key
  git-signers     that signing key is in ~/.config/git/allowed_signers
  fleet-signer    (optional) the authentication key is in agent_swarm_allowed_signers in config.yml
  otp-slot2       (optional) OTP slot 2 is programmed: occupancy only, the secret is not verified
  hardware        model and firmware (information only: never counts as a difference)
There is one signing key by design: only the YubiKey that holds it can sign, so the signing rows are yes/NO for the holder
(the serial in its comment, else the single serial in ~/.config/laptop-setup/signing-yubikeys) and n/a for the others.
Not checked here, because they need a touch or the vault open: live SSH authentication, the resident credential on the key,
and whether the vault decrypts with each key; the guided fix covers them.
"""
import argparse
import glob
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
OK, MISSING, UNKNOWN, NA, INFO = 'yes', 'NO', '?', 'n/a', 'info'
REQUIRED_RECIPIENTS = ('laptop-secrets', 'health', 'house')
OPTIONAL_ROWS = ('fleet-signer', 'otp-slot2')
BUSY = 'card busy or plugin failed: gpgconf --kill scdaemon, then re-run'
AGENTS_RUNNING = ('scdaemon/yubikey-agent is running; the plugin would signal it: gpgconf --kill scdaemon (or stop yubikey-agent), '
                  'then re-run, or pass --force-piv')
NO_RECIPIENTS = 'recipients file not found'
NO_LISTED = 'recipients file lists no recipient'
BAD_LISTING = 'listing recipient not valid'
AGE_TIMEOUT = 10
MAX_AGE_TIMEOUT = 3600  # a larger YUBIKEY_CHECK_AGE_TIMEOUT is ignored

# What fixes a row that differs: shown next to it; the guided fix (make yubikey-sync) uses the same text.
FIX = {
    'piv-age': 'make vault-add-key with every key plugged in (an enrolled one opens the vault; it enrols the lowest-serial key without a recipient; NOPIN=1 for a spare)',
    'recipients': 'make vault-add-key for laptop-secrets; health and house: make add-yubikey in that repository',
    'recipients:chrome-bookmarks': 'make chrome-bookmarks-keys SERIAL=<that key\'s serial>',
    'fido-pin': 'make ssh-keys (sets the FIDO2 PIN, then makes the SSH key)',
    'ssh-sk': 'make ssh-keys with only that key plugged in',
    'github-auth': 'make github-ssh-keys',
    'github-signing': 'make github-ssh-keys (the signing key is made by make vault-signing-key)',
    'git-signers': 'make vault-signing-key, then make ssh dotfiles',
    'fleet-signer': 'make fleet-sign KEY=<that key\'s .pub> (two touches)',
    'otp-slot2': 'make setup-yubikeys (a full re-enrolment with a new secret: only if the older HMAC helper is still used)',
}


def run(argv, timeout=30, merge_stderr=False):
    """(status, stdout) of a command; status None when it cannot run (not installed, timed out)."""
    env = dict(os.environ)
    if os.environ.get('YUBIKEY_CHECK_NO_BREW') != '1':
        # Homebrew's directory is searched last on macOS (ykman, age-plugin-yubikey, gh); it does not exist on Linux.
        env['PATH'] = os.pathsep.join(p for p in (os.environ.get('PATH', ''), '/opt/homebrew/bin') if p)
    try:
        done = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
                              timeout=timeout, stdin=subprocess.DEVNULL, env=env)
    except (OSError, ValueError, OverflowError, subprocess.TimeoutExpired):
        return None, ''
    # bytes decoded here, so that no newline translation turns a lone carriage return into a line break
    return done.returncode, done.stdout.decode('utf-8', errors='replace')


def split_lines(text):
    """Lines the way age and Go split them: at newline only, a trailing carriage return dropped. str.splitlines also breaks at
    U+2028, U+2029, NEL and more, which would let a name inside a plugin listing start a line of its own."""
    return [line[:-1] if line.endswith('\r') else line for line in text.split('\n')]


def plugged_serials():
    rc, out = run(['ykman', 'list', '--serials'])
    return sorted({line.strip() for line in split_lines(out) if line.strip().isdigit()}, key=int) if rc == 0 else None


def key_info(serial):
    rc, out = run(['ykman', '--device', serial, 'info'])
    if rc != 0:
        return None
    fields = dict(m.groups() for m in re.finditer(r'^(Device type|Firmware version): *(.+)$', out, re.M))
    return f"{fields.get('Device type', '?')} fw {fields.get('Firmware version', '?')}"


def process_gone(path):
    """True only when the process directory certainly no longer exists (ENOENT); success or any other error is not an answer."""
    try:
        os.stat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def agents_running():
    """True when a process named scdaemon or yubikey-agent runs, or when that cannot be established: age-plugin-yubikey would
    signal it on a PC/SC sharing violation. Only a complete listing with no match says False. Linux: /proc/*/comm
    (YUBIKEY_CHECK_PROC_DIR replaces /proc, for tests); elsewhere pgrep -x."""
    procdir = os.environ.get('YUBIKEY_CHECK_PROC_DIR') or '/proc'
    names = ('scdaemon', 'yubikey-agent')
    if os.path.isdir(procdir):
        try:
            pids = [entry for entry in os.listdir(procdir) if entry.isdigit()]
        except OSError:
            return True
        if not pids:  # a real /proc always lists at least this process: nothing listed means the listing is not to be trusted
            return True
        for pid in pids:
            try:
                comm = (Path(procdir) / pid / 'comm').read_bytes().decode('utf-8', errors='replace').strip()
            except (FileNotFoundError, ProcessLookupError):
                comm = None
            except OSError:
                return True
            if comm in names:
                return True
            if not comm and not process_gone(os.path.join(procdir, pid)):
                return True  # its name cannot be told (missing, unreadable or empty comm) and it is not known to be gone
        return False
    for name in names:
        rc, _ = run(['pgrep', '-x', name])
        if rc != 1:
            return True
    return False


def age_recipients(force=False):
    """({serial: [recipient, ...]} or None, detail). None when the plugin was not run (scdaemon or yubikey-agent is running and
    would be signalled by the plugin on a sharing violation; force overrides) or the probe failed (not installed, timed out,
    failed, card busy, output without a serial header). One call, never retried. An empty listing (the card answered, no
    identities) is {}. Old output: a "# Serial: N, Slot: M" header and a bare age1... line; plugin 0.6.0 prints tagged
    recipients (each age1... line must be a valid recipient: a key with an invalid one is unknown) and may keep the older recipient in a "#   Recipient: age1..." line of its own."""
    if not force and agents_running():
        return None, AGENTS_RUNNING
    try:
        timeout = float(os.environ.get('YUBIKEY_CHECK_AGE_TIMEOUT') or AGE_TIMEOUT)
    except ValueError:
        timeout = AGE_TIMEOUT
    if not (math.isfinite(timeout) and 0 < timeout <= MAX_AGE_TIMEOUT):
        timeout = AGE_TIMEOUT
    rc, out = run(['age-plugin-yubikey', '--list'], timeout=timeout, merge_stderr=True)
    if rc != 0 or re.search(r'failed|busy', out, re.I):
        return None, BUSY
    if not out.strip():
        return {}, ''
    found, serial = {}, None
    for line in split_lines(out):
        m = re.match(r'#\s*Serial:\s*(\d+)', line)
        if m:
            serial = m.group(1)
            found.setdefault(serial, [])
            continue
        m = re.match(r'#\s+Recipient:\s*(age1.*?)\s*$', line) or re.match(r'(age1.*?)\s*$', line)
        if serial and m:
            # every recipient the listing gives must be valid bech32 (checksum, whole bytes): one that is not makes the key unknown
            if found[serial] is not None and recipient_ok(m.group(1)):
                if m.group(1) not in found[serial]:
                    if line.startswith('#'):
                        found[serial].append(m.group(1))
                    else:
                        found[serial].insert(0, m.group(1))  # prefer a current recipient when enrolling
            else:
                found[serial] = None
    return (found, '') if found else (None, BUSY)


PIN_WARNING = re.compile(r'\s*(?:NOTE: )?(?:The FIDO )?PIN is (?:disabled and must be changed(?: before it can be used!)?'
                         r'|temporarily blocked\.?(?: Remove and re-insert the YubiKey(?: to unblock)?\.?)?|blocked\.?)\s*')


def fido_pin(serial):
    """(status, detail) for the FIDO2 PIN, read strictly: only ykman 5.x's exact shapes count, anything else is unknown. The PIN
    line is "PIN: N attempt(s) remaining" (N above 0: yes, 0: no) or "PIN: Not set" (no). Separate whole lines such as "NOTE: The
    FIDO PIN is disabled and must be changed before it can be used!" or "PIN is temporarily blocked. ..." make the key unusable
    (no, the sentence as detail); a line that merely contains such words does not."""
    rc, out = run(['ykman', '--device', serial, 'fido', 'info'])
    if rc is None:
        return UNKNOWN, 'ykman did not answer'
    lines = split_lines(out)
    for line in lines:
        if PIN_WARNING.fullmatch(line):
            return MISSING, line.strip()
    pins = [line for line in lines if re.match(r'\s*PIN:', line)]
    if rc == 0 and len(pins) == 1:
        if re.fullmatch(r'\s*PIN:\s*Not set\s*', pins[0]):
            return MISSING, 'PIN not set'
        m = re.fullmatch(r'\s*PIN:\s*(\d+) attempt\(s\) remaining\s*', pins[0])
        if m:
            detail = f'{m.group(1)} attempt(s) remaining'
            return (OK, detail) if int(m.group(1)) > 0 else (MISSING, detail)
    return UNKNOWN, 'unrecognised ykman fido info output'


def otp_slot2(serial):
    """(status, detail): slot occupancy only."""
    detail = 'slot occupancy only; the secret is not verified'
    rc, out = run(['ykman', '--device', serial, 'otp', 'info'])
    m = re.search(r'^Slot 2: *(.+)$', out, re.M)
    if rc != 0 or not m:
        return UNKNOWN, ''
    return (OK if m.group(1).strip().lower().startswith('programmed') else MISSING), detail


BECH32 = 'qpzry9x8gf2tvdw0s3jn54khce6mua7l'


def bech32_valid(text):
    """True when text is a valid lowercase bech32 string (hrp, separator 1, data, six checksum characters), without bech32's
    90-character limit, which age does not apply."""
    pos = text.rfind('1')
    hrp, data = text[:pos], text[pos + 1:]
    if pos < 1 or len(data) < 6 or any(not 33 <= ord(c) <= 126 for c in hrp) or any(c not in BECH32 for c in data) or hrp != hrp.lower():
        return False
    chk = 1
    for value in [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp] + [BECH32.index(c) for c in data]:
        top = chk >> 25
        chk = (chk & 0x1ffffff) << 5 ^ value
        for i, generator in enumerate((0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3)):
            chk ^= generator if (top >> i) & 1 else 0
    return chk == 1


MAX_LINE = 8192  # bytes; a longer line of any kind is not understood
MAX_FILE = 1 << 20  # bytes; a larger file is far beyond any real recipients file


def bech32_payload(text):
    """The bytes a valid bech32 string carries (5-bit data regrouped to 8 bits, strict: fewer than five leftover bits, all zero),
    or None when the string is not valid bech32 or its padding is not."""
    if not bech32_valid(text):
        return None
    acc = bits = 0
    out = bytearray()
    for char in text[text.rfind('1') + 1:-6]:
        acc = (acc << 5) | BECH32.index(char)
        bits += 5
        if bits >= 8:
            bits -= 8
            out.append((acc >> bits) & 255)
        acc &= (1 << bits) - 1
    return bytes(out) if bits < 5 and acc == 0 else None


def recipient_ok(line):
    """True for a bech32 age1 recipient: a plain one (hrp exactly "age") carrying 32 bytes, or a plugin recipient age1<name> (name
    of lowercase letters, digits and + . _ -) carrying whole bytes. Anything else is not understood."""
    payload = bech32_payload(line) if line.startswith('age1') else None
    if payload is None:
        return False
    if line.rfind('1') == 3:
        return len(payload) == 32
    return re.fullmatch(r'[a-z0-9+._-]+', line[4:line.rfind('1')]) is not None


def recipient_tokens(path):
    """(set, detail) of the age1 recipients a file lists. Stricter than age, not a copy of it: a line must be empty, start with #
    (a comment) or be a recipient age1... as recipient_ok describes; anything not understood makes the whole file unknown
    (None, why with the line number), including SSH key lines (SSH recipients are not evaluated), any line over 8192 bytes and a
    file over 1 MiB. Lines end at a newline only. Also None when the file cannot be read, is not UTF-8 or lists no recipient."""
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return None, NO_RECIPIENTS
    if len(raw) > MAX_FILE:
        return None, 'recipients file is far beyond any real recipients file'
    try:
        text = raw.decode('utf-8')
    except ValueError:
        return None, 'recipients file is not valid UTF-8'
    found = set()
    for number, line in enumerate(split_lines(text), 1):
        if len(line.encode('utf-8')) > MAX_LINE:
            return None, f'recipients file has a line that is not understood (over {MAX_LINE} bytes): {number}'
        if not line or line.startswith('#'):
            continue
        if re.match(r'(?:sk-)?(?:ssh|ecdsa)-', line):
            return None, f'recipients file has SSH recipient lines, which are not evaluated: {number}'
        if not recipient_ok(line):
            return None, f'recipients file has a line that is not understood: {number}'
        found.add(line)
    return (found, '') if found else (None, NO_LISTED)


def github_user(config):
    """dotfiles_github_user from config.yml, read the way scripts/vault-shared.sh reads it, or None."""
    try:
        text = Path(config).read_text()
    except (OSError, ValueError):
        return None
    for line in split_lines(text):
        m = re.match(r'^dotfiles_github_user:(.*)$', line)
        if m:
            user = re.sub(r'[ \'"]', '', m.group(1).split('#', 1)[0].replace('!unsafe', ''))
            return user if re.fullmatch(r'[A-Za-z0-9-]+', user) and user != 'CHANGE_ME' else None
    return None


def vault_dir(home, config):
    """The laptop-secrets checkout the way scripts/vault-shared.sh picks it: SECRETS_DIR, else ~/src/<dotfiles_github_user>/
    laptop-secrets; None when neither is set."""
    if os.environ.get('SECRETS_DIR'):
        return Path(os.environ['SECRETS_DIR'])
    user = github_user(config)
    return home / 'src' / user / 'laptop-secrets' if user else None


def recipients_files(home, config):
    """{name: (set | None, detail)}: laptop-secrets, health and house always (None and a detail when not found, unreadable,
    invalid or ambiguous), then chrome-bookmarks when its file exists. YUBIKEY_SYNC_RECIPIENTS=path:path replaces the search
    (files found by their directory name). Otherwise laptop-secrets is the vault's own checkout (never another clone that
    happens to be named so), health and house are ~/src/*/<name>/recipients, chrome-bookmarks this checkout's."""
    explicit = os.environ.get('YUBIKEY_SYNC_RECIPIENTS')
    named = [(Path(p).parent.name, Path(p)) for p in explicit.split(':') if p] if explicit else []

    def candidates(name):
        if explicit:
            found = [p for n, p in named if n == name]
        elif name == 'laptop-secrets':
            vault = vault_dir(home, config)
            if vault is None or not vault.is_dir():
                return None
            found = [vault / 'recipients']
        elif name == 'chrome-bookmarks':
            found = [ROOT / 'chrome-bookmarks' / 'recipients']
        else:
            found = [Path(p) for p in sorted(glob.glob(str(home / 'src' / '*' / name / 'recipients')))]
        unique = {}
        for p in found:
            unique.setdefault(os.path.realpath(p), p)
        return list(unique.values())

    result = {}
    for name in REQUIRED_RECIPIENTS + ('chrome-bookmarks',):
        paths = candidates(name)
        if name == 'chrome-bookmarks' and not any(p.exists() for p in paths or []):
            continue
        if paths is None:
            result[name] = (None, 'vault checkout not found (SECRETS_DIR, or dotfiles_github_user in config.yml)')
        elif len(paths) > 1:
            result[name] = (None, f'ambiguous: {len(paths)} files named {name}/recipients')
        elif not paths:
            result[name] = (None, NO_RECIPIENTS)
        else:
            result[name] = recipient_tokens(paths[0])
    return result


# A public key line carries its type, the base64 blob, then a comment.
BLOB = re.compile(r'(?:sk-)?ssh-ed25519(?:@openssh\.com)?\s+([A-Za-z0-9+/=]+)')


def ssh_blob(line):
    m = BLOB.search(line)
    return m.group(1) if m else None


def ssh_stub(home, serial, names):
    """(line, blob) of the first public key file among names whose comment is yubikey-<serial>, else None."""
    for path in names:
        try:
            line = split_lines(Path(path).read_text().strip())[0]
        except (OSError, ValueError, IndexError):
            continue
        if line.split()[-1:] == [f'yubikey-{serial}'] and ssh_blob(line):
            return line
    return None


def auth_key_files(home):
    ssh = home / '.ssh'
    # the directory is literal (a bracket in HOME is not glob syntax), as github-ssh-keys.sh quotes it
    return [ssh / 'id_ed25519_sk.pub'] + [Path(p) for p in sorted(glob.glob(glob.escape(str(ssh)) + '/id_ed25519_sk_backup*.pub'))]


def github_blobs(kind):
    """The key blobs GitHub lists for the signed-in user (kind: keys or ssh_signing_keys), None when gh cannot say."""
    rc, out = run(['gh', 'api', '--hostname', 'github.com', f'user/{kind}', '--paginate', '--jq', '.[].key'], timeout=60)
    if rc != 0:
        return None
    blobs = {ssh_blob(line) for line in split_lines(out) if ssh_blob(line)}
    return blobs if blobs or not out.strip() else None


def file_blobs(path):
    """Blobs in a file, ignoring comment lines; empty when the file does not exist, None when it cannot be read."""
    try:
        lines = split_lines(Path(path).read_text())
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        return None
    return {b for b in (ssh_blob(line) for line in lines if not line.lstrip().startswith('#')) if b}


def swarm_signer_blobs(config):
    """Blobs under agent_swarm_allowed_signers in config.yml: a block list or a flow list ([...], one line or several)."""
    try:
        text = Path(config).read_text()
    except (OSError, ValueError):
        return None
    found, mode = set(), None
    for line in split_lines(text):
        stripped = line.strip()
        if mode == 'flow':
            body = line.split('#', 1)[0]
            found.update(BLOB.findall(body))
            if ']' in body:
                mode = None
            continue
        m = re.match(r'^agent_swarm_allowed_signers\s*:\s*(.*)$', line)
        if m:
            rest = m.group(1).split('#', 1)[0]
            if rest.strip().startswith('['):
                found.update(BLOB.findall(rest))
                mode = None if ']' in rest else 'flow'
            else:
                mode = 'block'
        elif mode == 'block':
            if stripped.startswith('#') or not stripped:
                continue
            if re.match(r'^\s*-(\s|$)', line):
                found.update(BLOB.findall(line.split(' #', 1)[0]))
            else:
                mode = None
    return found


def signing_holder(home, signing_line):
    """The serial that holds the vault's signing key: the comment yubikey-<serial> on the key, else the one serial recorded in
    ~/.config/laptop-setup/signing-yubikeys, else None."""
    m = re.search(r'\byubikey-(\d+)\s*$', signing_line)
    if m:
        return m.group(1)
    try:
        serials = {s.strip() for s in split_lines((home / '.config' / 'laptop-setup' / 'signing-yubikeys').read_text())
                   if s.strip().isdigit()}
    except (OSError, ValueError):
        return None
    return next(iter(serials)) if len(serials) == 1 else None


def yes(flag):
    return UNKNOWN if flag is None else (OK if flag else MISSING)


def collect(serials, home, config, otp=False, force_piv=False):
    """{row: {serial: (status, detail)}} in display order."""
    rows = {}

    def put(row, serial, status, detail=''):
        rows.setdefault(row, {})[serial] = (status, detail)

    ages, age_why = age_recipients(force_piv)
    files = recipients_files(home, config)
    gh_auth, gh_sign = github_blobs('keys'), github_blobs('ssh_signing_keys')
    signers, swarm = file_blobs(home / '.config' / 'git' / 'allowed_signers'), swarm_signer_blobs(config)
    # An agent cannot read ~/.ssh: the SSH rows are then unknown, not missing (run the check yourself).
    readable = os.access(home / '.ssh', os.R_OK | os.X_OK)
    signing_line, signing_state = None, 'missing'  # missing: no such file (n/a); unreadable: cannot say (?); ok
    if readable:
        try:
            signing_line = split_lines((home / '.ssh' / 'id_ed25519_sk_signing.pub').read_text().strip())[0]
            signing_state = 'ok' if ssh_blob(signing_line) else 'unreadable'
        except FileNotFoundError:
            pass
        except (OSError, ValueError, IndexError):
            signing_state = 'unreadable'
    signing_blob = ssh_blob(signing_line) if signing_state == 'ok' else None
    holder = signing_holder(home, signing_line) if signing_blob else None
    skip_otp = (os.environ.get('YUBIKEY_CHECK_PLATFORM') or sys.platform) == 'darwin' and not otp
    for serial in serials:
        mine = None if ages is None else ages.get(serial, set())
        why = age_why if ages is None else BAD_LISTING
        if mine is None:
            put('piv-age', serial, UNKNOWN, why)
        else:
            put('piv-age', serial, yes(bool(mine)), f'{len(mine)} recipient(s)' if mine else 'no age identity on the key')
        for name, (listing, detail) in files.items():
            if listing is None:
                put(f'recipients:{name}', serial, UNKNOWN, detail)
            elif mine is None:
                put(f'recipients:{name}', serial, UNKNOWN, why)
            else:
                put(f'recipients:{name}', serial, yes(any(r in listing for r in mine)))
        put('fido-pin', serial, *fido_pin(serial))
        stub = ssh_stub(home, serial, auth_key_files(home)) if readable else None
        if not readable:
            put('ssh-sk', serial, UNKNOWN, '~/.ssh is not readable here')
        else:
            put('ssh-sk', serial, OK if stub else MISSING, '' if stub else f'no key file with comment yubikey-{serial}')
        blob = ssh_blob(stub) if stub else None

        def key_row(row, blobs, why):
            if not readable:
                put(row, serial, UNKNOWN, '~/.ssh is not readable here')
            elif blobs is None:
                put(row, serial, UNKNOWN, why)
            else:
                put(row, serial, yes(blob in blobs) if blob else MISSING, '' if blob else 'no SSH key file for it here')

        key_row('github-auth', gh_auth, 'gh could not say')
        for row, blobs in (('github-signing', gh_sign), ('git-signers', signers)):
            if not readable:
                put(row, serial, UNKNOWN, '~/.ssh is not readable here')
            elif signing_state == 'unreadable':
                put(row, serial, UNKNOWN, 'the signing key file ~/.ssh/id_ed25519_sk_signing.pub cannot be read')
            elif signing_state == 'missing':
                put(row, serial, NA, 'no signing key here (make vault-signing-key)')
            elif holder is None:
                put(row, serial, UNKNOWN, 'which key holds the signing key is unknown (~/.config/laptop-setup/signing-yubikeys)')
            elif holder != serial:
                put(row, serial, NA, f'one signing key by design, held by {holder}')
            elif blobs is None:
                put(row, serial, UNKNOWN, 'gh could not say' if row == 'github-signing' else 'allowed_signers is not readable')
            else:
                put(row, serial, yes(signing_blob in blobs))
        key_row('fleet-signer', swarm, 'config.yml is not readable')
        if skip_otp:
            put('otp-slot2', serial, UNKNOWN, 'skipped on macOS (Input Monitoring prompt): --otp to include')
        else:
            put('otp-slot2', serial, *otp_slot2(serial))
        put('hardware', serial, INFO, key_info(serial) or '?')
    return rows


def fix_for(row):
    return FIX.get(row) or FIX.get(row.split(':')[0], '')


def compare(rows, serials):
    """({problem row: what is wrong}, [unchecked rows]). A required row is a problem when any key is NO (all NO: missing on all
    keys); an optional row only when the keys disagree. A "?" never hides a problem; n/a and info are skipped."""
    problems, unchecked = {}, []
    for row, per_key in rows.items():
        if row == 'hardware':
            continue
        states = {s: per_key[s][0] for s in serials}
        if UNKNOWN in states.values():
            unchecked.append(row)
        missing = [s for s, st in states.items() if st == MISSING]
        known = [s for s, st in states.items() if st in (OK, MISSING)]
        if not missing:
            continue
        if row in OPTIONAL_ROWS:
            if len(missing) < len(known):
                problems[row] = 'differs: missing on ' + ', '.join(missing)
        elif len(missing) == len(known) and len(known) == len(serials):
            problems[row] = 'missing on all keys'
        elif len(missing) == len(known):
            problems[row] = 'missing on ' + ', '.join(missing)
        else:
            problems[row] = 'differs: missing on ' + ', '.join(missing)
    return problems, unchecked


def render(rows, serials, problems, unchecked, out=print):
    width = max(len(r) for r in rows) + 2
    out(f"{'':{width}}" + ''.join(f'{s:>14}' for s in serials))
    for row, per_key in rows.items():
        mark = f'  <- {problems[row]}' if row in problems else ('  <- not checked' if row in unchecked else '')
        out(f'{row:{width}}' + ''.join(f'{per_key[s][0] if row != "hardware" else "":>14}' for s in serials) + mark)
        if row == 'hardware':
            for s in serials:
                out(f'    {s}: {per_key[s][1]}')
    notes = {}
    for row, per_key in rows.items():
        if row == 'hardware':
            continue
        for s in serials:
            status, detail = per_key[s]
            if detail and status in (MISSING, UNKNOWN, NA):
                notes.setdefault((row, detail), []).append(s)
    if notes:
        out('')
        for (row, detail), keys in notes.items():
            out(f'{row} ({", ".join(keys)}): {detail}')
    for row in problems:
        out(f'\n{row}: {fix_for(row)}')
    if unchecked:
        out('\nnot checked (a tool is missing, busy or not signed in): ' + ', '.join(unchecked))
    if problems:
        out(f'\n{len(problems)} row(s) with a problem' + (f', {len(unchecked)} not checked.' if unchecked else '.'))
    elif unchecked:
        out(f'\nNo problem found, but {len(unchecked)} row(s) were not checked.')
    else:
        out('\nThe keys are equivalent.')


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        print(f'ERROR: {message}', file=sys.stderr)
        sys.exit(3)


def main(argv=None):
    ap = Parser(description='Compare the plugged-in YubiKeys (read-only).')
    ap.add_argument('serials', nargs='*', help='serials to compare (default: the keys plugged in)')
    ap.add_argument('--json', action='store_true')
    ap.add_argument('--otp', action='store_true', help='also read OTP slot 2 on macOS (can trigger an Input Monitoring prompt)')
    ap.add_argument('--home', default=str(Path.home()), help=argparse.SUPPRESS)
    ap.add_argument('--config', default=os.environ.get('LAPTOP_SETUP_CONFIG', str(ROOT / 'config.yml')), help=argparse.SUPPRESS)
    ap.add_argument('--force-piv', action='store_true',
                    help='run age-plugin-yubikey even when scdaemon or yubikey-agent is running (the plugin then signals it)')
    args = ap.parse_args(argv)
    try:
        return check(args)
    except Exception as err:  # never a traceback and never exit 1 (which means a problem was found)
        print(f'ERROR: {type(err).__name__}: {err}', file=sys.stderr)
        return 3


def check(args):
    plugged = plugged_serials()
    if plugged is None:
        print('ERROR: ykman is not installed or could not list keys: make packages (or make bootstrap)', file=sys.stderr)
        return 3
    serials = args.serials or plugged
    bad = [s for s in serials if not s.isdigit()]
    if bad or len(serials) < 2 or len(set(serials)) != len(serials):
        print(f'ERROR: need two or more different serials; plugged in: {" ".join(plugged) or "none"}', file=sys.stderr)
        return 3
    missing = [s for s in serials if s not in plugged]
    if missing:
        print(f'ERROR: not plugged in: {" ".join(missing)} (plugged in: {" ".join(plugged) or "none"})', file=sys.stderr)
        return 3
    rows = collect(serials, Path(args.home), args.config, otp=args.otp, force_piv=args.force_piv)
    problems, unchecked = compare(rows, serials)
    if args.json:
        print(json.dumps({'serials': serials, 'rows': {r: {s: {'status': v[0], 'detail': v[1]} for s, v in k.items()}
                                                       for r, k in rows.items()},
                          'differ': list(problems), 'problems': problems, 'unchecked': unchecked,
                          'fix': {r: fix_for(r) for r in problems}}, indent=1))
    else:
        render(rows, serials, problems, unchecked)
    return 1 if problems else (2 if unchecked else 0)


if __name__ == '__main__':
    sys.exit(main())
