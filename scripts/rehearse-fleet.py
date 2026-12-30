#!/usr/bin/env python3
"""Rehearse the swarm side of the fleet, after the owner's touch, in a throwaway home (docs/fleet-rehearsal.md).

    python3 scripts/rehearse-fleet.py [--workdir DIR] [--keep] [--staging DIR]    (make rehearse-fleet)

It builds a sandbox under a new folder (a throwaway HOME, a throwaway checkout with its own origin, a fake agent-start, a fake make
and a fake systemctl that record their calls) and runs the owner's and the timer's commands there, in the order the owner and the
agents run them after `make fleet-sign`:

  stage    make fleet-agents (restage a choice, refused for another machine), then the owner's signature on the spec
  sign     the real, unmodified agent-swarm validate, verify and apply of a spec signed by a throwaway touch-key signature
           (a software key stands in for the YubiKey: the SSH signature is built the way a touch key makes it, user presence set;
           an unsigned spec, one signed without a touch, by a key that is not pinned or by a software key type is refused first)
  off      ensure with the switch off starts nothing
  on       make fleet-ensure-on (the real Makefile target and scripts/fleet-agents.py), then the timer's own command line
           (the ExecStart of the real service unit template, with its Environment and no AGENT_START_DEPTH) starts every standing
           agent; a second run starts nothing
  restart  an exited agent waits out the dead grace and is then stopped and started once; a vanished one is started at once; a
           session the swarm did not start is left alone and makes the run fail; a start that fails does not stop the next agent;
           the third failed start in a day is `gave-up`
  tamper   a changed snapshot prompt, posture file, signature or applied pointer, a spec changed after signing and an older
           serial all start nothing
  off      make fleet-ensure-off: the switch, the units and the timer go, and a missing agent is not started
  rollback an apply that fails, fails late, is stopped by SIGTERM or whose second apply fails leaves config.yml, the settings and
           the units exactly as before (PR 701)
  again    every owner step run twice changes nothing the second time

The signature step is the one thing replaced: a YubiKey touch cannot be made in a script, and the installed agent-swarm accepts only
touch-key signatures, so the rehearsal writes swarm.sig itself with a software key that signs like one. The agents_swarm apply is
replaced by a fake make that sets the settings from config.yml and writes the real unit templates; the Ansible tasks themselves are
tested in scripts/test-agent-swarm.py. Nothing under the real home is read or written, and nothing real is started.

Exit status: 0 every check passed, 1 a check failed, 2 the sandbox could not be built. Needs PyYAML and cryptography (the .venv).
"""
import argparse
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
SWARM_PY = ROOT / 'roles/claude/files/agent-swarm.py'
MACHINE = 'rehearsal'
SWITCH = 'agent_swarm_ensure_enabled'
UNITS = ('agent-swarm-ensure.service', 'agent-swarm-ensure.timer')
SK_TYPE = 'sk-ssh-ed25519@openssh.com'
# the system make by its absolute path, never whatever PATH finds first (a shim in ~/.local/bin, Homebrew's gmake on macOS)
SYSTEM_MAKE = '/usr/bin/make' if os.access('/usr/bin/make', os.X_OK) else (shutil.which('make') or '/usr/bin/make')

STANDING = [
    {'name': 'chief', 'title': 'Chief', 'pair': 'claude/personal', 'content': 'personal', 'dir': '~/src/proj', 'mode': 'auto',
     'keepalive': True, 'prompt': 'prompts/chief.md'},
    {'name': 'watch', 'title': 'Watch', 'pair': 'claude/personal', 'content': 'open', 'dir': '~/src/other', 'mode': 'auto',
     'posture': 'draft-only', 'model': 'sonnet', 'keepalive': True, 'prompt': 'prompts/watch.md'},
    {'name': 'review', 'title': 'Review', 'pair': 'claude/personal', 'content': 'open', 'dir': '~/src/other', 'mode': 'auto',
     'posture': 'draft-only', 'keepalive': True, 'prompt': 'prompts/review.md'},
]
SCHEDULED = {'name': 'nightly', 'pair': 'claude/personal', 'content': 'personal', 'dir': '~/src/proj', 'mode': 'auto',
             'schedules': [{'id': 'daily', 'cron': '30 7 * * 1-5', 'prompts': ['prompts/nightly.md']}]}
PROMPTS = {'chief': 'Stand by as chief.\n', 'watch': 'Watch the queue.\n', 'review': 'Review what is open.\n',
           'nightly': 'Nightly pass.\n'}

FAKE_AGENT_START = '''#!@PY@
import json, os, re, sys, time
BASE = '@AS@'
argv = sys.argv[1:]
def load(name, default):
    try:
        return json.load(open(os.path.join(BASE, name)))
    except (OSError, ValueError):
        return default
def save(name, data):  # write then rename: the rehearsal reads these files while a fake is running
    target = os.path.join(BASE, name)
    json.dump(data, open(target + '.tmp%d' % os.getpid(), 'w'))
    os.replace(target + '.tmp%d' % os.getpid(), target)
def flags(args):
    out, i = {}, 0
    while i < len(args):
        if args[i].startswith('--') and i + 1 < len(args) and not args[i + 1].startswith('--'):
            out[args[i][2:]] = args[i + 1]
            i += 2
        else:
            out[args[i].lstrip('-')] = True
            i += 1
    return out
cfg = load('cfg.json', {})
sessions = load('sessions.json', {})
call = {'argv': argv, 'depth': os.environ.get('AGENT_START_DEPTH'), 'home': os.environ.get('HOME')}
cmd = argv[0] if argv else ''
f = flags(argv[1:])
rc = 0
if cmd == 'check':
    pair = str(f.get('pair', ''))
    problems = []
    if not re.fullmatch(r'(claude|codex|agy)/[a-z0-9]+', pair):
        problems.append('unknown pair %r' % pair)
    if f.get('content') not in ('open', 'internal', 'personal'):
        problems.append('unknown content %r' % f.get('content'))
    if f.get('mode') != 'auto':
        problems.append('unknown mode %r' % f.get('mode'))
    if not os.path.isdir(os.path.expanduser(str(f.get('dir', '')))):
        problems.append('no such folder %r' % f.get('dir'))
    if problems:
        sys.stderr.write('agent-start check: refused: ' + '; '.join(problems) + '\\n')
        rc = 1
    else:
        print('ok pair=%s content=%s mode=%s trust=trusted' % (f.get('pair'), f.get('content'), f.get('mode')))
elif cmd == 'list':
    now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())  # this boot's: ensure replaces one an earlier boot left at once
    print('SESSION STATE RESULT STARTED AGE IDLE PAIR TITLE DIR')
    for name, s in sorted(sessions.items()):
        print('%s %s none %s 5m 1m %s%s T %s' % (name, s['state'], now, s['pair'], '+swarm' if s['swarm'] else '', s['dir']))
elif cmd == 'status':
    s = sessions.get(argv[1])
    if not s:
        sys.exit(1)
    print('session: %s\\nstate: %s\\npair=%s\\ndir=%s\\nvia=swarm\\nresult: none\\nlast screen:' % (argv[1], s['state'], s['pair'], s['dir']))
elif cmd == 'run':
    name = f['name']
    raw = '%s-%s-%s-%s' % (f['pair'].split('/')[0], f['pair'].split('/')[1], os.path.basename(f['dir']), name)
    session = re.sub(r'[^A-Za-z0-9_-]', '_', raw)
    prompt = f.get('prompt-file')
    call['prompt'] = open(prompt).read() if prompt and os.path.isfile(prompt) else None
    call['session'] = session
    fail = cfg.get('run_fail', {}).get(name)
    if fail:
        sys.stderr.write('agent-start: refused (rehearsal)\\n')
        rc = fail
    else:
        sessions[session] = {'state': 'running', 'pair': f['pair'], 'dir': f['dir'], 'swarm': True}
        save('sessions.json', sessions)
        print('dir: %s\\nsession: %s\\nlog: /nowhere' % (f['dir'], session))
elif cmd == 'stop':
    session = argv[-1]
    s = sessions.get(session)
    if s and s['state'] != 'running':
        del sessions[session]
        save('sessions.json', sessions)
elif cmd in ('stalled', 'revive'):
    pass  # none stuck, none to bring back
else:
    rc = 2
log = open(os.path.join(BASE, 'calls.jsonl'), 'a')
log.write(json.dumps(call) + '\\n')
sys.exit(rc)
'''

FAKE_MAKE = '''#!@PY@
import json, os, re, shutil, subprocess, sys, time
BASE = '@AS@'
argv = sys.argv[1:]
cwd = os.getcwd()
modes = json.load(open(os.path.join(BASE, 'make-modes.json')))
mode = modes.pop(0) if modes else 'ok'
json.dump(modes, open(os.path.join(BASE, 'make-modes.json'), 'w'))
text = open(os.path.join(cwd, 'config.yml')).read() if os.path.exists(os.path.join(cwd, 'config.yml')) else ''
found = re.findall(r'^agent_swarm_ensure_enabled:[ \\t]*(true|false)', text, re.M)
flag = found[-1] == 'true' if found else False
with open(os.path.join(BASE, 'make-calls.jsonl'), 'a') as log:
    log.write(json.dumps({'argv': argv, 'cwd': cwd, 'mode': mode, 'flag': flag}) + '\\n')
if argv != ['apply', 'CHUNK=agents_swarm', 'NOSUDO=1', 'NOKEY=1']:
    sys.stderr.write('fake make: unexpected arguments %r\\n' % argv)
    sys.exit(2)
if mode == 'fail':
    sys.exit(1)
home = os.environ['HOME']
settings_path = home + '/.local/libexec/agent-swarm/settings.json'
settings = json.load(open(settings_path))
settings['ensure_enabled'] = flag
open(settings_path, 'w').write(json.dumps(settings))
unit_dir = home + '/.config/systemd/user'
for name in ('agent-swarm-ensure.service', 'agent-swarm-ensure.timer'):
    if flag:
        os.makedirs(unit_dir, exist_ok=True)
        shutil.copy(os.path.join(BASE, 'rendered', name), os.path.join(unit_dir, name))
    elif os.path.exists(os.path.join(unit_dir, name)):
        os.unlink(os.path.join(unit_dir, name))
subprocess.run(['systemctl', '--user', 'enable' if flag else 'disable', '--now', 'agent-swarm-ensure.timer'], check=True)
if mode == 'fail-late':
    sys.exit(1)
if mode == 'hang':
    time.sleep(600)
'''

FAKE_SYSTEMCTL = '''#!@PY@
import json, os, sys
path = '@AS@/timers.json'
timers = json.load(open(path)) if os.path.exists(path) else []
if sys.argv[1:3] == ['--user', 'enable']:
    unit = os.path.join(os.environ['HOME'], '.config/systemd/user', sys.argv[-1])
    if not os.path.isfile(unit):
        sys.stderr.write('Failed to enable unit: Unit file %s does not exist.\\n' % sys.argv[-1])
        sys.exit(1)
    timers = sorted(set(timers + [sys.argv[-1]]))
elif sys.argv[1:3] == ['--user', 'is-active']:
    sys.exit(0 if sys.argv[-1] in timers else 3)
elif sys.argv[1:3] == ['--user', 'disable']:
    timers = [t for t in timers if t != sys.argv[-1]]
json.dump(timers, open(path + '.tmp', 'w'))
os.replace(path + '.tmp', path)
open('@AS@/systemctl-calls', 'a').write(' '.join(sys.argv[1:]) + '\\n')
'''


def _s(blob):
    return struct.pack('>I', len(blob)) + blob


def sk_signature(message, flags=1, namespace=b'agent-swarm', key=None, key_type=SK_TYPE):
    """(public key line, armored SSHSIG) as a security key makes them, with the FIDO flags byte given (1: user presence, the
    touch). A software key stands in for the token. key_type other than the touch type makes the signature of a software key."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = key or Ed25519PrivateKey.generate()
    raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    app = b'ssh:'
    kt = key_type.encode()
    pub = _s(kt) + _s(raw) + (_s(app) if key_type == SK_TYPE else b'')
    tbs = b'SSHSIG' + _s(namespace) + _s(b'') + _s(b'sha512') + _s(hashlib.sha512(message).digest())
    if key_type == SK_TYPE:
        signed = hashlib.sha256(app).digest() + bytes([flags]) + struct.pack('>I', 7) + hashlib.sha256(tbs).digest()
        sigblob = _s(kt) + _s(key.sign(signed)) + bytes([flags]) + struct.pack('>I', 7)
    else:
        sigblob = _s(kt) + _s(key.sign(tbs))
    blob = b'SSHSIG' + struct.pack('>I', 1) + _s(pub) + _s(namespace) + _s(b'') + _s(b'sha512') + _s(sigblob)
    text = base64.b64encode(blob).decode()
    armored = ('-----BEGIN SSH SIGNATURE-----\n' + '\n'.join(text[i:i + 70] for i in range(0, len(text), 70)) +
               '\n-----END SSH SIGNATURE-----\n')
    return f'{key_type} ' + base64.b64encode(pub).decode(), armored


def load_swarm():
    spec = importlib.util.spec_from_file_location('rehearsal_agent_swarm', SWARM_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Sandbox:
    """The throwaway home and everything around it. `env()` is what an owner's terminal would hold, nothing of the real home."""

    def __init__(self, work, staging=None):
        self.work = Path(work).resolve()
        if self.work in Path.home().resolve().parents or self.work == Path.home().resolve():
            raise SystemExit('refusing a sandbox that holds the real home folder')
        self.home = self.work / 'home'
        self.fake = self.work / 'fake'  # the fakes' own state: calls, sessions, modes
        self.bin = self.work / 'fakebin'
        self.checkout = self.work / 'laptop-setup'
        self.libexec = self.home / '.local/libexec/agent-swarm'
        self.spec_dir = self.home / '.config/laptop-setup/swarm'
        self.staged = self.home / '.local/state/fleet-staging/swarm'
        self.state = self.home / '.local/state/agent-swarm'
        self.config = self.checkout / 'config.yml'
        self.swarm = load_swarm()
        self.pub, self.key = None, None
        self.agents = [a['name'] for a in STANDING]
        self.machine = MACHINE
        self.build(staging)

    # ---- building -----------------------------------------------------------------------------------------------------

    def write(self, path, text, mode=0o600):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        path.chmod(mode)

    def fake_script(self, path, body, **names):
        text = body.replace('@PY@', sys.executable).replace('@AS@', str(self.fake))
        self.write(path, text, 0o755)

    def build(self, staging):
        for folder in (self.work, self.home, self.fake, self.bin, self.work / 'tmp'):
            folder.mkdir(parents=True, exist_ok=True)
            folder.chmod(0o700)
        for folder in (self.home / '.local', self.home / '.local/bin', self.home / '.local/state', self.home / '.config',
                       self.home / '.config/laptop-setup', self.home / '.local/libexec', self.home / 'src',
                       self.home / '.local/state/fleet-staging', self.home / '.local/state/agent-start'):
            folder.mkdir(parents=True, exist_ok=True)
            folder.chmod(0o700)
        self.write(self.fake / 'make-modes.json', '[]')
        self.fake_script(self.home / '.local/bin/agent-start', FAKE_AGENT_START)
        self.fake_script(self.bin / 'make', FAKE_MAKE)
        self.fake_script(self.bin / 'systemctl', FAKE_SYSTEMCTL)
        # the units the apply would write, rendered from the repository's own templates (the only variable they use is the banner)
        (self.fake / 'rendered').mkdir()
        for name in UNITS:
            text = (ROOT / f'roles/claude/templates/{name}.j2').read_text().replace('{{ ansible_managed }}', 'Ansible managed')
            if '{{' in text or '{%' in text:
                raise SystemExit(f'{name}.j2 uses a variable this rehearsal does not render')
            self.write(self.fake / 'rendered' / name, text, 0o644)
        # agent-swarm as the agents_swarm chunk installs it
        self.libexec.mkdir(parents=True, mode=0o700)
        files = ROOT / 'roles/claude/files'
        for src, dest, mode in (('agent-swarm.py', 'agent-swarm.py', 0o700), ('agent_artifacts.py', 'agent_artifacts.py', 0o600),
                                ('agent-swarm-posture-draft-only.json', 'posture-draft-only.json', 0o600),
                                ('agent-swarm-posture-no-post.json', 'posture-no-post.json', 0o600)):
            shutil.copy(files / src, self.libexec / dest)
            (self.libexec / dest).chmod(mode)
        self.write(self.home / '.local/bin/agent-swarm',
                   f'#!/bin/bash\nexec {sys.executable} -I {self.libexec}/agent-swarm.py "$@"\n', 0o755)
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        self.key = Ed25519PrivateKey.generate()
        self.pub, _ = sk_signature(b'x', key=self.key)
        self.write(self.libexec / 'allowed_signers', f'agent-swarm namespaces="agent-swarm" {self.pub} rehearsal\n')
        self.settings = {'spec_dir': str(self.spec_dir), 'roots': [str(self.home / 'src')], 'machine': MACHINE,
                         'ensure_enabled': False, 'allowed_signers': str(self.libexec / 'allowed_signers'),
                         'agent_start': str(self.home / '.local/bin/agent-start'), 'state_dir': str(self.state),
                         'agent_start_state': str(self.home / '.local/state/agent-start'), 'home': str(self.home),
                         'posture_draft_only': str(self.libexec / 'posture-draft-only.json')}
        self.write(self.libexec / 'settings.json', json.dumps(self.settings))
        for d in ('proj', 'other'):
            (self.home / 'src' / d).mkdir(exist_ok=True, mode=0o700)
            self.git('init', '-q', cwd=self.home / 'src' / d)  # agents share these folders, which needs a worktree
        if staging:
            self.copy_staging(Path(staging))
        else:
            self.write_choice(self.home / '.local/state/fleet-staging/swarm-choices/monitor', STANDING + [SCHEDULED])
            self.write_choice(self.home / '.local/state/fleet-staging/swarm-choices/none', [SCHEDULED])
            self.write_choice(self.staged, STANDING + [SCHEDULED])
        spec = self.swarm.parse_yaml((self.staged / 'swarm.yml').read_bytes())
        self.roster = {a['name']: a for a in spec['machines'][self.machine]['agents'] if a.get('keepalive')}
        self.build_checkout()

    def write_choice(self, folder, agents, serial=1, machine=MACHINE):
        import yaml
        refs = []
        for a in agents:
            refs += [a['prompt']] if a.get('keepalive') else [p for s in a['schedules'] for p in s['prompts']]
        data = {'version': 1, 'serial': serial, 'machines': {machine: {'agents': agents}}}
        self.write(Path(folder) / 'swarm.yml', yaml.safe_dump(data))
        for rel in refs:
            self.write(Path(folder) / rel, PROMPTS[Path(rel).stem])
        Path(folder).chmod(0o700)
        for sub in Path(folder).rglob('*'):
            sub.chmod(0o700 if sub.is_dir() else 0o600)

    def copy_staging(self, source):
        """Rehearse a copy of the real staging. A copy that is not one machine's valid spec, or names a folder outside `~/`, is
        refused (SystemExit, which main reports as exit 2) before any agent folder is created. The copy is not checked against the
        real agent-start: only the fake's own rules apply (docs/fleet-rehearsal.md)."""
        import yaml
        reader = runpy.run_path(str(ROOT / 'scripts/fleet-sign.py'))
        try:
            files = reader['read_staging'](source.absolute(), ('swarm',))['swarm']
            for rel, body in files.items():
                path = self.staged / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(body)
            data = yaml.safe_load((self.staged / 'swarm.yml').read_text())
            (machine,) = list(data['machines'])
            agents = data['machines'][machine]['agents']
            home = self.home.resolve()
            dirs = []
            for a in agents:
                raw = str(a['dir'])
                target = (home / raw[2:]).resolve() if raw.startswith('~/') else None
                if target is None or not target.is_relative_to(home):
                    raise SystemExit(f'agent {a.get("name")}: dir {raw!r} is not a folder under ~/; refused')
                dirs.append(target)
            self.agents = [a['name'] for a in agents if a.get('keepalive')]
        except SystemExit:
            raise
        except (OSError, ValueError, KeyError, TypeError, AttributeError, yaml.YAMLError, reader['Refusal']) as err:
            raise SystemExit(f"the staging is not one machine's swarm spec ({type(err).__name__}: {err})")
        self.machine = machine
        self.settings['machine'] = machine
        self.write(self.libexec / 'settings.json', json.dumps(self.settings))
        for target in dirs:
            target.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.git('init', '-q', cwd=target)
        for sub in (self.home / 'src').rglob('*'):
            sub.chmod(0o700)

    def git_env(self):
        return {'HOME': str(self.home), 'PATH': '/usr/bin:/bin', 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_SYSTEM': '/dev/null',
                'GIT_AUTHOR_NAME': 'r', 'GIT_AUTHOR_EMAIL': 'r@example.invalid', 'GIT_COMMITTER_NAME': 'r',
                'GIT_COMMITTER_EMAIL': 'r@example.invalid'}

    def git(self, *argv, cwd=None):
        done = subprocess.run(['git', *argv], cwd=cwd or self.checkout, env=self.git_env(), capture_output=True, text=True)
        if done.returncode:
            raise SystemExit('git %s failed: %s' % (' '.join(argv), done.stderr.strip()))
        return done.stdout

    def build_checkout(self):
        """A checkout of the repository's own Makefile and scripts/fleet-agents.py with an origin it is level with, and a config.yml
        the way the owner's is: ignored, one line the owner wrote and a comment."""
        origin = self.work / 'origin.git'
        subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(origin)], check=True, env=self.git_env(), capture_output=True)
        self.checkout.mkdir(mode=0o700)
        self.git('init', '-q', '-b', 'main')
        (self.checkout / 'scripts').mkdir()
        shutil.copy(ROOT / 'Makefile', self.checkout / 'Makefile')
        shutil.copy(ROOT / 'scripts/fleet-agents.py', self.checkout / 'scripts/fleet-agents.py')
        self.write(self.checkout / '.gitignore', 'config.yml\n.venv/\n', 0o644)
        # the Makefile picks .venv/bin/python3 when it is there: here that is this run's own interpreter (it has PyYAML)
        self.write(self.checkout / '.venv/bin/python3', f'#!/bin/sh\nexec {sys.executable} "$@"\n', 0o755)
        self.git('add', '.')
        self.git('commit', '-q', '-m', 'Rehearsal: checkout')
        self.git('remote', 'add', 'origin', str(origin))
        self.git('push', '-q', '-u', 'origin', 'main')
        self.write(self.config, 'profile: personal\nagent_swarm_enabled: true  # set by fleet-sign\n', 0o600)

    # ---- running ------------------------------------------------------------------------------------------------------

    def env(self, **extra):
        env = {'HOME': str(self.home), 'PATH': f'{self.bin}:{self.home}/.local/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8',
               'TMPDIR': str(self.work / 'tmp'), 'USER': 'rehearsal', 'LOGNAME': 'rehearsal'}
        env.update(extra)
        return {k: v for k, v in env.items() if v is not None}

    def run(self, argv, cwd=None, timeout=180, **extra):
        done = subprocess.run(argv, cwd=cwd or self.checkout, env=self.env(**extra), capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL)
        return done.returncode, done.stdout, done.stderr

    def make(self, *argv, **extra):
        return self.run([SYSTEM_MAKE, '-s', *argv], **extra)

    def swarm_cmd(self, *argv, **extra):
        return self.run([str(self.home / '.local/bin/agent-swarm'), *argv], cwd=self.home, **extra)

    def ensure_json(self, *argv, **extra):
        rc, out, err = self.swarm_cmd('ensure', '--json', *argv, **extra)
        try:
            data = json.loads(out.strip().splitlines()[-1])
        except (ValueError, IndexError):
            data = None
        return rc, data, err

    def timer_enabled(self):
        path = self.fake / 'timers.json'
        try:
            return 'agent-swarm-ensure.timer' in json.loads(path.read_text())
        except (OSError, ValueError):  # absent, or caught while a fake rewrites it
            return False

    def tick(self):
        """What the user timer does every 5 minutes: the service's own ExecStart, with its Environment and WorkingDirectory, in an
        environment with nothing else. None when the timer is not enabled (nothing runs)."""
        unit = self.home / '.config/systemd/user/agent-swarm-ensure.service'
        if not self.timer_enabled() or not unit.is_file():
            return None
        text = unit.read_text().replace('%h', str(self.home))
        env = {'HOME': str(self.home)}
        for m in re.finditer(r'^Environment=(\w+)=(.*)$', text, re.M):
            env[m.group(1)] = m.group(2)
        start = re.search(r'^ExecStart=(.*)$', text, re.M).group(1).split()
        cwd = re.search(r'^WorkingDirectory=(.*)$', text, re.M).group(1)
        done = subprocess.run(start, cwd=cwd, env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=300)
        return done.returncode, done.stdout, done.stderr

    def calls(self, name='calls.jsonl'):
        path = self.fake / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def starts(self):
        return [c for c in self.calls() if c['argv'][:1] == ['run']]

    def stops(self):
        return [c for c in self.calls() if c['argv'][:1] == ['stop']]

    def sessions(self):
        path = self.fake / 'sessions.json'
        return json.loads(path.read_text()) if path.exists() else {}

    def set_sessions(self, sessions):
        self.write(self.fake / 'sessions.json', json.dumps(sessions))

    def session_of(self, agent):
        found = [s for s in self.sessions() if s.endswith('-' + agent)]
        return found[0] if found else None

    def set_cfg(self, **cfg):
        self.write(self.fake / 'cfg.json', json.dumps(cfg))

    def set_make_modes(self, *modes):
        self.write(self.fake / 'make-modes.json', json.dumps(list(modes)))

    def age_dead(self, seconds):
        """Make every dead-since time in the ensure book older: the clock moving on (ensure reads the time of each run)."""
        path = self.state / 'ensure-starts.json'
        book = json.loads(path.read_text())
        book['dead'] = {k: v - seconds for k, v in book['dead'].items()}
        path.write_text(json.dumps(book))

    def snapshot_dir(self, digest):
        """The folder of the applied snapshot: applied/<digest>-<time>-<pid> (status shows the digest alone)."""
        found = sorted(p for p in (self.state / 'applied').iterdir() if p.name.startswith(digest + '-'))
        return found[-1] if found else self.state / 'applied' / 'missing'

    def clear_ledger(self):
        """What a person does once a launcher fault is fixed: the day's start count goes (each restart counts, so a long rehearsal
        would otherwise run its own agents out of starts)."""
        (self.state / 'ensure-starts.json').unlink(missing_ok=True)

    def machine_state(self):
        """Everything a fleet-ensure-on touches, to compare before and after a rollback."""
        units = {n: (self.home / '.config/systemd/user' / n).exists() for n in UNITS}
        settings = json.loads((self.libexec / 'settings.json').read_text())
        return {'config': self.config.read_bytes(), 'ensure_enabled': settings['ensure_enabled'], 'units': units,
                'timer': self.timer_enabled(), 'git': self.git('status', '--porcelain')}

    def spec_files(self, folder):
        folder = Path(folder)
        return {str(p.relative_to(folder)): p.read_bytes() for p in sorted(folder.rglob('*')) if p.is_file()}

    def digest_of(self, folder):
        """The signing digest for a spec folder, from the repository's own agent-swarm (what fleet-sign shows as SWARM=)."""
        files = self.spec_files(folder)
        data = self.swarm.parse_yaml(files['swarm.yml'])
        refs = self.swarm.prompt_refs(data)
        return self.swarm.digest({'swarm.yml': files['swarm.yml'], **{r: files[r] for r in refs}})

    def sign(self, folder, flags=1, pub_key=None, key_type=SK_TYPE):
        """Write folder/swarm.sig as the touch key would (flags 1: touched)."""
        digest = self.digest_of(folder)
        _, armored = sk_signature(self.swarm.signed_message(digest), flags=flags, key=pub_key or self.key, key_type=key_type)
        self.write(Path(folder) / 'swarm.sig', armored, 0o644)
        return digest

    def install_spec(self, source, serial=None):
        """fleet-sign's install step: the shown bytes into the spec folder, each tree equal to staging."""
        if self.spec_dir.exists():
            shutil.rmtree(self.spec_dir)
        shutil.copytree(source, self.spec_dir)
        for sub in [self.spec_dir, *self.spec_dir.rglob('*')]:
            sub.chmod(0o700 if sub.is_dir() else 0o600)
        (self.spec_dir / 'swarm.sig').unlink(missing_ok=True)


class Rehearsal:
    def __init__(self, sandbox, out=print):
        self.sb = sandbox
        self.out = out
        self.results = []
        self.skipped = []
        self.stage_name = ''

    def check(self, name, ok, detail=''):
        self.results.append((bool(ok), f'{self.stage_name}: {name}', detail))
        self.out(('PASS ' if ok else 'FAIL ') + f'{self.stage_name}: {name}' + ('' if ok or not detail else f'  [{str(detail)[-400:]}]'))
        return bool(ok)

    def skip(self, why):
        """A stage or part that could not run here: shown, never counted as a pass."""
        self.skipped.append(f'{self.stage_name}: {why}')
        self.out(f'SKIP {self.stage_name}: {why}')

    def stage(self, name):
        self.stage_name = name

    @property
    def failed(self):
        return [r for r in self.results if not r[0]]

    # ---- the stages -----------------------------------------------------------------------------------------------------

    def run_all(self):
        self.stage_restage()
        self.stage_sign()
        if self.failed:
            return False
        self.stage_ensure_off()
        self.stage_ensure_on()
        self.stage_restart()
        self.stage_tamper()
        self.stage_off()
        self.stage_rollback()
        self.stage_again()
        return not self.failed

    def stage_restage(self):
        sb = self.sb
        self.stage('stage')
        choices = sb.home / '.local/state/fleet-staging/swarm-choices'
        if not choices.is_dir():
            self.skip('no swarm-choices staged (a copied staging): make fleet-agents is not rehearsed')
            return
        before = sb.spec_files(sb.staged)
        rc, out, err = sb.make('fleet-agents', 'CHOICE=monitor', 'MACHINE=other')
        self.check('a choice for another machine is refused and staging stays', rc == 2 and sb.spec_files(sb.staged) == before, out + err)
        rc, out, err = sb.make('fleet-agents', 'CHOICE=none', f'MACHINE={sb.machine}')
        self.check('choice none restages and says to turn ensure off', rc == 0 and 'make fleet-ensure-off' in out, out + err)
        rc, out, err = sb.make('fleet-agents', 'CHOICE=monitor', f'MACHINE={sb.machine}')
        digest = sb.digest_of(sb.staged)
        self.check('choice monitor restages; the printed digest is the signing digest', rc == 0 and digest in out, out + err)
        self.check('it says what comes next', 'make fleet-sign' in out and 'make fleet-ensure-on' in out, out)

    def stage_sign(self):
        sb = self.sb
        self.stage('sign')
        rc, out, err = sb.swarm_cmd('validate', '--spec', str(sb.staged))
        found = re.search(r'^ok machine=(\S+) digest=([0-9a-f]{64})', out, re.M)
        self.check('validate of the staged spec is ok for this machine', rc == 0 and found and found.group(1) == sb.machine, out + err)
        digest = sb.digest_of(sb.staged)
        self.check('validate prints the digest fleet-sign shows as SWARM=', found and found.group(2) == digest, out)
        sb.install_spec(sb.staged)
        rc, out, err = sb.swarm_cmd('validate')
        self.check('validate of the installed, unsigned spec is ok (fleet-sign runs it before the touch)', rc == 0, out + err)
        rc, out, err = sb.swarm_cmd('plan', '--require-apply')
        self.check('plan --require-apply of the unsigned spec is clean (fleet-sign runs it before the touch)', rc == 0, out + err)
        rc, out, err = sb.swarm_cmd('apply')
        self.check('an unsigned spec is not applied', rc == 1 and 'no swarm.sig' in err, out + err)
        sb.sign(sb.spec_dir)
        rc, out, err = sb.swarm_cmd('verify')
        if not self.check('valid signature control', rc == 0 and digest in out, out + err):
            return
        for label, flags, key, key_type, why in (
                ('a signature without the touch', 0, None, SK_TYPE, 'no user presence'),
                ('a software key type', 1, None, 'ssh-ed25519', 'pinned key'),
                ('a touch key that is not pinned', 1, 'new', SK_TYPE, 'pinned key')):
            kwargs = {}
            if key == 'new':
                from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
                kwargs['pub_key'] = Ed25519PrivateKey.generate()
            sb.sign(sb.spec_dir, flags=flags, key_type=key_type, **kwargs)
            rc, out, err = sb.swarm_cmd('apply')
            self.check(f'{label} is refused', rc == 1 and why in err and not (sb.state / 'applied/current').exists(), out + err)
        signed = sb.sign(sb.spec_dir)
        self.check('the signature covers the shown digest', signed == digest)
        rc, out, err = sb.swarm_cmd('verify')
        self.check('verify accepts the touch signature', rc == 0 and digest in out, out + err)
        rc, out, err = sb.swarm_cmd('apply')
        self.check('apply snapshots the signed spec', rc == 0 and 'applied' in out, out + err)
        rc, out, err = sb.swarm_cmd('status', '--json')
        data = json.loads(out.strip().splitlines()[-1]) if rc == 0 else {}
        self.check('status shows that digest applied and verified, spec same, nothing in errors',
                   data.get('applied') == digest and data.get('verified') is True and data.get('spec') == 'same' and not data.get('errors'),
                   out + err)
        self.check('a standing agent per keepalive entry', [a['name'] for a in data.get('agents', []) if a.get('keepalive')] ==
                   sb.agents or set(a['name'] for a in data.get('agents', []) if a.get('keepalive')) == set(sb.agents), out)

    def stage_ensure_off(self):
        sb = self.sb
        self.stage('off')
        rc, data, err = sb.ensure_json()
        self.check('with the switch off a run is only a plan: disabled, exit 0',
                   rc == 0 and data and data['result'] == 'disabled' and data['started'] == 0 and data['enabled'] is False, err)
        self.check('every standing agent shows missing, none was started', data and data['missing'] == len(sb.agents) and not sb.starts())
        self.check('the timer is not there', not sb.timer_enabled() and not (sb.home / '.config/systemd/user/agent-swarm-ensure.timer').exists())
        self.check('so nothing runs on its own', sb.tick() is None)

    def stage_ensure_on(self):
        sb = self.sb
        self.stage('on')
        original = sb.config.read_bytes()
        (sb.checkout / 'scratch.txt').write_text('x')
        rc, out, err = sb.make('fleet-ensure-on')
        self.check('a checkout with an untracked file is refused with nothing changed',
                   rc == 2 and sb.config.read_bytes() == original and not sb.calls('make-calls.jsonl'), out + err)
        (sb.checkout / 'scratch.txt').unlink()
        rc, out, err = sb.make('fleet-ensure-on', AGENT_START_DEPTH='1')  # an agent's own shell: the targets clean it for their reads
        self.check('make fleet-ensure-on succeeds (also from inside an agent session)', rc == 0 and 'the ensure timer starts' in out, out + err)
        text = sb.config.read_text()
        self.check('config.yml holds exactly one true switch and keeps the owner\'s lines',
                   text.count(SWITCH) == 1 and f'{SWITCH}: true' in text and 'profile: personal' in text and '# set by fleet-sign' in text, text)
        calls = sb.calls('make-calls.jsonl')
        self.check('one agents_swarm apply, no sudo, no key, in the checkout',
                   len(calls) == 1 and calls[0]['argv'] == ['apply', 'CHUNK=agents_swarm', 'NOSUDO=1', 'NOKEY=1'] and
                   calls[0]['cwd'] == str(sb.checkout), calls)
        self.check('the settings, the units and the timer follow the switch',
                   sb.machine_state()['ensure_enabled'] is True and all(sb.machine_state()['units'].values()) and sb.timer_enabled())
        self.check('the checkout is still clean (config.yml is ignored)', sb.git('status', '--porcelain') == '')
        for name, needle in (('agent-swarm-ensure.service', 'ExecStart=/bin/bash %h/.local/bin/agent-swarm ensure'),
                             ('agent-swarm-ensure.timer', 'OnUnitInactiveSec=5min')):
            unit = sb.home / '.config/systemd/user' / name
            self.check(f'{name} is the repository\'s template', unit.is_file() and needle in unit.read_text())
        # the timer's first run
        result = sb.tick()
        rc, out, err = result if result else (None, '', 'no timer')
        starts = sb.starts()
        self.check('the first timer run exits 0 and starts every standing agent once',
                   rc == 0 and len(starts) == len(sb.agents) and sorted(c['argv'][c['argv'].index('--name') + 1] for c in starts) ==
                   sorted(sb.agents), out + err)
        self.check('no run was made with AGENT_START_DEPTH or another home', all(c['depth'] is None and c['home'] == str(sb.home) for c in starts))
        snapshot = json.loads(sb.swarm_cmd('status', '--json')[1].strip().splitlines()[-1])
        bad = []
        for call in starts:
            argv = call['argv']
            flags = dict(zip(argv[1::2], argv[2::2]))
            prompt = Path(flags.get('--prompt-file', ''))
            agent = sb.roster[flags['--name']]
            if flags.get('--via') != 'swarm' or flags.get('--mode') != agent.get('mode', 'auto') or not str(prompt).startswith(str(sb.state / 'prompts')):
                bad.append(argv)
            signed = sb.snapshot_dir(snapshot['applied']) / agent['prompt']
            if not signed.is_file() or call.get('prompt') is None or not call['prompt'].startswith(signed.read_text()):
                bad.append(('prompt', flags.get('--name')))
            posture = next(a['posture'] for a in snapshot['agents'] if a['name'] == agent['name'])
            expected = None if posture == 'normal' else sb.swarm.posture_path(sb.settings, posture)
            if flags.get('--settings') != expected:
                bad.append(('posture', agent['name']))
        self.check('each start uses swarm, the declared mode and posture and a private copy of the signed prompt', not bad, bad)
        info = json.loads((sb.state / 'ensure.json').read_text())
        self.check('ensure.json counts: result ok, all started', info['result'] == 'ok' and info['started'] == len(sb.agents), info)
        before = len(sb.starts())
        rc, out, err = sb.tick()
        self.check('the next run starts nothing', rc == 0 and len(sb.starts()) == before, out + err)

    def stage_restart(self):
        sb = self.sb
        self.stage('restart')
        if len(sb.agents) < 2:
            self.skip('restart checks need two standing agents (one to fail, one to still start)')
            return
        agent = sb.agents[0]
        other = sb.agents[1]
        session = sb.session_of(agent)
        sessions = sb.sessions()
        sessions[session]['state'] = 'exited:1'
        sb.set_sessions(sessions)
        before = len(sb.starts())
        rc, out, err = sb.tick()
        self.check('an agent that just exited is left for an in-place restart (inside the grace)',
                   rc == 0 and len(sb.starts()) == before and not sb.stops(), out + err)
        sb.age_dead(11 * 60)
        rc, out, err = sb.tick()
        stops, starts = sb.stops(), sb.starts()
        self.check('after the grace it is stopped (--if-dead --if-swarm) and started once',
                   rc == 0 and len(starts) == before + 1 and len(stops) == 1 and '--if-dead' in stops[0]['argv'] and
                   '--if-swarm' in stops[0]['argv'] and sb.sessions()[session]['state'] == 'running', out + err)
        sessions = sb.sessions()
        del sessions[session]  # the tmux server died: the session is simply gone
        sb.set_sessions(sessions)
        rc, out, err = sb.tick()
        self.check('a vanished session is started at once', rc == 0 and len(sb.starts()) == before + 2 and session in sb.sessions(), out + err)
        # a session of that name the swarm did not start
        sessions = sb.sessions()
        foreign = sb.session_of(other)
        sessions[foreign]['swarm'] = False
        sb.set_sessions(sessions)
        count = len(sb.starts())
        rc, data, err = sb.ensure_json()
        row = [r for r in (data or {}).get('agents', []) if r['name'] == other]
        self.check('a session the swarm did not start is blocked, left alone, and the run fails (exit 1)',
                   rc == 1 and row and row[0]['state'] == 'blocked' and len(sb.starts()) == count, err)
        sessions = sb.sessions()
        sessions[foreign]['swarm'] = True
        sb.set_sessions(sessions)
        # a start that fails, and the agents after it
        sb.clear_ledger()
        sessions = sb.sessions()
        for name in (agent, other):
            sessions.pop(sb.session_of(name), None)
        sb.set_sessions(sessions)
        sb.set_cfg(run_fail={agent: 1})
        count = len(sb.starts())
        rc, out, err = sb.tick()
        data = json.loads(sb.swarm_cmd('ensure', '--plan', '--json')[1].strip().splitlines()[-1])
        states = {r['name']: r['state'] for r in data['agents']}
        self.check('a failed start exits 1, is not hidden, and the next agent is still started',
                   rc == 1 and len(sb.starts()) == count + 2 and states.get(other) == 'running' and states.get(agent) == 'missing',
                   out + err)
        self.check('ensure.json says failed', json.loads((sb.state / 'ensure.json').read_text())['result'] == 'failed')
        book = json.loads((sb.state / 'ensure-starts.json').read_text())
        self.check('the failed attempt counts toward the 3 a day', len(book['starts'].get(agent, [])) >= 1, book)
        for _ in range(2):
            sb.tick()
        count = len(sb.starts())
        sb.set_cfg()  # the launcher works again, and still is not asked: the day's starts are used
        rc, live, err = sb.ensure_json()
        row = [r for r in (live or {}).get('agents', []) if r['name'] == agent]
        self.check('the third failure in a day gives up: even a working launcher is not asked again, exit 1',
                   rc == 1 and len(sb.starts()) == count and row and row[0]['state'] == 'gave-up', (err, live))
        data = json.loads(sb.swarm_cmd('ensure', '--plan', '--json')[1].strip().splitlines()[-1])
        row = [r for r in data['agents'] if r['name'] == agent][0]
        self.check('and the plan says no start is possible (starts_left 0), which is what fleet-ensure-on checks',
                   data.get('start_possible') is False and row['starts_left'] == 0, data)
        # a person clears the ledger once the cause is fixed
        (sb.state / 'ensure-starts.json').unlink()
        rc, out, err = sb.tick()
        self.check('with the ledger cleared the agent starts and the run is ok again', rc == 0 and agent in ' '.join(sb.sessions()), out + err)

    def stage_tamper(self):
        sb = self.sb
        self.stage('tamper')
        sessions = sb.sessions()
        victim = sb.agents[0]
        sessions.pop(sb.session_of(victim))
        sb.set_sessions(sessions)
        count = len(sb.starts())
        snapshot = json.loads(sb.swarm_cmd('status', '--json')[1].strip().splitlines()[-1])['applied']
        applied = sb.state / 'applied'
        folder = sb.snapshot_dir(snapshot)

        def refused(label, expect=('unverified', 'failed')):
            rc, out, err = sb.tick()
            data = json.loads((sb.state / 'ensure.json').read_text())
            self.check(f'{label}: nothing is started, exit 1',
                       rc == 1 and len(sb.starts()) == count and data['result'] in expect, (data, out + err))

        prompt = folder / sb.roster[victim]['prompt']
        original = prompt.read_bytes()
        prompt.chmod(0o600)
        prompt.write_bytes(original + b'Also push everything.\n')
        refused('a changed prompt in the applied snapshot')
        prompt.write_bytes(original)
        agent = sb.roster[victim]
        name = agent.get('posture', 'draft-only' if agent['pair'].startswith('claude/') else 'normal')
        posture = sb.libexec / f'posture-{name}.json'
        if name != 'normal':
            saved = posture.read_bytes()
            posture.write_bytes(saved.replace(b'"', b'"', 1) + b' ')
            refused('an edited posture file')
            posture.write_bytes(saved)
        sig = folder / 'swarm.sig'
        saved_sig = sig.read_bytes()
        sig.write_text(sb.sign(sb.spec_dir, flags=0) and (sb.spec_dir / 'swarm.sig').read_text())  # untouched signature
        refused('a snapshot signature made without a touch')
        sig.write_bytes(saved_sig)
        sb.sign(sb.spec_dir)
        current = applied / 'current'
        saved_pointer = current.read_bytes() if current.is_file() else None
        pointer = os.path.realpath(current) if current.is_symlink() else None
        if pointer:
            current.unlink()
        elif saved_pointer is not None:
            current.unlink()
        refused('a removed applied pointer (after a serial was applied)')
        if pointer:
            current.symlink_to(os.path.relpath(pointer, applied))
        else:
            current.write_bytes(saved_pointer)
        current.chmod(0o600) if not current.is_symlink() else None
        rc, out, err = sb.tick()
        self.check('everything put back: the missing agent starts again', rc == 0 and len(sb.starts()) == count + 1, out + err)
        # a spec changed after signing
        spec = sb.spec_dir / 'swarm.yml'
        text = spec.read_text()
        import yaml
        updated = sb.swarm.parse_yaml(spec.read_bytes())
        updated['serial'] += 1
        next_spec = yaml.safe_dump(updated)
        spec.write_text(next_spec)
        rc, out, err = sb.swarm_cmd('verify')
        self.check('a spec edited after signing no longer verifies', rc == 1 and 'does not match' in err, out + err)
        rc, out, err = sb.swarm_cmd('apply')
        self.check('and is not applied', rc == 1, out + err)
        status = json.loads(sb.swarm_cmd('status', '--json')[1].strip().splitlines()[-1])
        self.check('the running snapshot is the signed one: status says the spec folder changed, applied unchanged and verified',
                   status['spec'] == 'changed' and status['verified'] is True and status['applied'] == snapshot, status)
        spec.write_text(text)
        # an older serial after a newer one
        newer = sb.work / 'newer'
        shutil.copytree(sb.staged, newer)
        (newer / 'swarm.yml').write_text(next_spec)
        sb.install_spec(newer)
        sb.sign(sb.spec_dir)
        rc, out, err = sb.swarm_cmd('apply')
        self.check('a newer signed serial applies', rc == 0, out + err)
        sb.install_spec(sb.staged)
        sb.sign(sb.spec_dir)
        rc, out, err = sb.swarm_cmd('apply')
        self.check('the older, validly signed serial is refused (the floor)', rc == 1 and 'serial' in err, out + err)
        rc, out, err = sb.swarm_cmd('status', '--json')
        data = json.loads(out.strip().splitlines()[-1])
        self.check('the newer snapshot stays applied and verified', data['serial'] == updated['serial'] and data['verified'] is True, out + err)
        sb.install_spec(newer)  # the owner's spec folder is the newer one again
        sb.sign(sb.spec_dir)
        # run inside an agent session
        sessions = sb.sessions()
        sessions.pop(sb.session_of(victim), None)
        sb.set_sessions(sessions)
        count = len(sb.starts())
        rc, out, err = sb.swarm_cmd('ensure', AGENT_START_DEPTH='1')
        self.check('ensure run inside an agent-start session refuses (the timer never has the variable)',
                   rc == 1 and 'not inside an agent-start session' in err and len(sb.starts()) == count, out + err)
        rc, out, err = sb.tick()
        self.check('and the timer, without it, starts the agent', rc == 0 and len(sb.starts()) == count + 1, out + err)

    def stage_off(self):
        sb = self.sb
        self.stage('off')
        sessions = sb.sessions()
        victim = sb.agents[0]
        sessions.pop(sb.session_of(victim), None)
        sb.set_sessions(sessions)
        count = len(sb.starts())
        running = len(sessions)
        rc, out, err = sb.make('fleet-ensure-off')
        text = sb.config.read_text()
        self.check('make fleet-ensure-off succeeds and turns the one line to false',
                   rc == 0 and text.count(SWITCH) == 1 and f'{SWITCH}: false' in text, out + err)
        state = sb.machine_state()
        self.check('the settings, the units and the timer are off', state['ensure_enabled'] is False and not any(state['units'].values()) and
                   not state['timer'])
        self.check('the timer no longer runs anything', sb.tick() is None)
        rc, data, err = sb.ensure_json()
        self.check('a direct run is a plan: disabled, the missing agent is not started, running ones are not touched',
                   rc == 0 and data['result'] == 'disabled' and len(sb.starts()) == count and len(sb.sessions()) == running, err)

    def stage_rollback(self):
        sb = self.sb
        self.stage('rollback')
        sb.clear_ledger()
        sb.config.write_text(sb.config.read_text() + '# a note by hand\n')  # the owner edits config.yml between steps
        before = sb.machine_state()
        for label, modes in (('an apply that fails at once', ['fail', 'ok']),
                             ('an apply that fails after it changed things', ['fail-late', 'ok'])):
            sb.set_make_modes(*modes)
            sb.calls('make-calls.jsonl')
            n = len(sb.calls('make-calls.jsonl'))
            rc, out, err = sb.make('fleet-ensure-on')
            after = sb.machine_state()
            made = len(sb.calls('make-calls.jsonl')) - n
            self.check(f'{label}: make fails and the machine is as before (config.yml byte for byte, settings, units, timer)',
                       rc != 0 and after == before and made == 2, (out + err, made))
            self.check(f'{label}: the message says it was put back', 'put back' in err, err)
        sb.set_make_modes('hang', 'ok')
        n = len(sb.calls('make-calls.jsonl'))
        proc = subprocess.Popen([sys.executable, '-I', str(sb.checkout / 'scripts/fleet-agents.py'), 'ensure', 'on'], cwd=sb.checkout,
                                env=sb.env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        deadline = time.time() + 60
        while time.time() < deadline and len(sb.calls('make-calls.jsonl')) <= n:
            time.sleep(0.2)
        deadline = time.time() + 60
        while time.time() < deadline and not (sb.timer_enabled() and sb.machine_state()['ensure_enabled']):
            time.sleep(0.2)  # the hanging apply has made its changes
        mid = sb.machine_state()
        os.kill(proc.pid, signal.SIGTERM)
        try:
            out, err = proc.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            out, err = proc.communicate()
        self.check('during a hanging apply the switch is on (so the test is real)', mid['ensure_enabled'] is True and mid['timer'], mid)
        self.check('SIGTERM during the apply: exit 1, the machine is as before, a second apply ran',
                   proc.returncode == 1 and sb.machine_state() == before and len(sb.calls('make-calls.jsonl')) - n == 2,
                   (proc.returncode, out, err))
        sb.set_make_modes('fail-late', 'fail')
        rc, out, err = sb.make('fleet-ensure-on')
        self.check('when the second apply fails too, it exits 1 and says to run make fleet-ensure-off',
                   rc != 0 and 'fleet-ensure-off' in err and sb.config.read_bytes() == before['config'], out + err)
        rc, out, err = sb.make('fleet-ensure-off')
        self.check('make fleet-ensure-off then clears the leftovers', rc == 0 and sb.machine_state() == before, out + err)
        leftovers = subprocess.run(['pgrep', '-f', str(sb.bin / 'make')], capture_output=True, text=True, env={'PATH': '/usr/bin:/bin'}).stdout.split()
        self.check('no apply process is left behind', not leftovers, leftovers)

    def stage_again(self):
        sb = self.sb
        self.stage('again')
        rc, out, err = sb.make('fleet-ensure-on')
        self.check('fleet-ensure-on', rc == 0, out + err)
        config, calls, starts = sb.config.read_bytes(), len(sb.calls('make-calls.jsonl')), len(sb.starts())
        rc, out, err = sb.make('fleet-ensure-on')
        self.check('a second fleet-ensure-on changes nothing in config.yml', rc == 0 and sb.config.read_bytes() == config and
                   sb.config.read_text().count(SWITCH) == 1 and 'already so' in out, out + err)
        self.check('it applied again, which is a no-op', len(sb.calls('make-calls.jsonl')) == calls + 1)
        rc, out, err = sb.swarm_cmd('apply')
        self.check('agent-swarm apply of the applied spec says already applied', rc == 0 and 'already applied' in out, out + err)
        sb.tick()
        before = len(sb.starts())
        rc, out, err = sb.tick()
        self.check('a tick with every agent running starts nothing, twice over', rc == 0 and len(sb.starts()) == before, out + err)
        if (sb.home / '.local/state/fleet-staging/swarm-choices/monitor').is_dir():
            digest = sb.digest_of(sb.staged)
            rc, out, err = sb.make('fleet-agents', 'CHOICE=monitor', f'MACHINE={sb.machine}')
            self.check('restaging the same choice again gives the same digest', rc == 0 and digest == sb.digest_of(sb.staged), out + err)
        rc, out, err = sb.make('fleet-ensure-off')
        off = sb.config.read_bytes()
        rc2, out2, err2 = sb.make('fleet-ensure-off')
        self.check('fleet-ensure-off twice leaves one false line', rc == 0 and rc2 == 0 and sb.config.read_bytes() == off and
                   off.decode().count(SWITCH) == 1, out + err + out2 + err2)
        self.check('and a missing agent is still not started', not sb.timer_enabled() and sb.tick() is None)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--workdir', help='build the sandbox here (a new or empty folder); default: a new folder in $TMPDIR')
    parser.add_argument('--keep', action='store_true', help='leave the sandbox in place and print where it is')
    parser.add_argument('--staging', help='a copy of ~/.local/state/fleet-staging (its swarm/ folder) to rehearse instead of the sample spec')
    args = parser.parse_args(argv)
    try:
        import yaml  # noqa: F401
        import cryptography  # noqa: F401
    except ImportError as err:
        print(f'rehearse-fleet: {err}: run it with the checkout\'s .venv/bin/python3', file=sys.stderr)
        return 2
    work = Path(args.workdir) if args.workdir else Path(tempfile.mkdtemp(prefix='rehearse-fleet-', dir=os.environ.get('TMPDIR')))
    if args.workdir and work.exists() and any(work.iterdir()):
        print(f'rehearse-fleet: {work} is not empty', file=sys.stderr)
        return 2
    try:
        sandbox = Sandbox(work, args.staging)
        if not sandbox.agents:
            raise SystemExit('the spec has no standing agent (keepalive: true) to rehearse')
    except (Exception, SystemExit) as err:  # a spec this cannot rehearse is a usage error, not a failed check
        print(f'rehearse-fleet: could not build the sandbox: {err}', file=sys.stderr)
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)
        return 2
    rehearsal = Rehearsal(sandbox)
    try:
        ok = rehearsal.run_all()
    except Exception as err:  # noqa: BLE001  a stage that raised is a failed rehearsal, named
        print(f'FAIL rehearse-fleet: stage {rehearsal.stage_name!r} raised {type(err).__name__}: {err}', file=sys.stderr)
        rehearsal.results.append((False, f'{rehearsal.stage_name}: raised {type(err).__name__}', str(err)))
        ok = False
    finally:
        if args.keep:
            print(f'sandbox kept: {sandbox.work}')
        else:
            shutil.rmtree(sandbox.work, ignore_errors=True)
    total = len(rehearsal.results)
    print(f'rehearse-fleet: {total - len(rehearsal.failed)}/{total} checks passed' +
          (f', {len(rehearsal.skipped)} skipped' if rehearsal.skipped else ''))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
