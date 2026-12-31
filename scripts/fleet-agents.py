#!/usr/bin/env python3
"""The owner's two small steps around `make fleet-sign`, with no touch and no root.

  make fleet-agents CHOICE=none|mac-setup|monitor|monitor+mac-setup [MACHINE=<this machine's agent_swarm_machine>]
      Restages the agent set: copies ~/.local/state/fleet-staging/swarm-choices/CHOICE/ (swarm.yml and prompts/) over
      ~/.local/state/fleet-staging/swarm/, after `agent-swarm validate --spec` accepts the copy for this machine. A choice that does
      not validate, or that validates for another machine than MACHINE, is refused and staging is not touched. It prints the
      spec digest and the next command (`make fleet-sign`); signing stays the owner's.
  make fleet-ensure-on | fleet-ensure-off
      Sets `agent_swarm_ensure_enabled` in config.yml (one idempotent line) and applies the agents_swarm chunk (no sudo, no
      secret), in the checkout the command runs from (its config.yml), which must be clean and not ahead of its upstream. `on`
      refuses unless `agent-swarm ensure --plan` is clean for the applied, signed spec (exit 0, no blocked row, at least one
      standing agent, and reports start_possible) and while `logins --json` says that a standing agent's account is signed out (its
      three starts a day would go to a login screen, and the agent would stay down until the next day); after the apply the plan must read ok with a standing agent, enabled and start_possible
      true, or the command fails and says to run fleet-ensure-off. A failed or stopped apply, a plan that cannot be read, ctrl-C and
      SIGTERM or SIGHUP anywhere after the edit begins take back the line this run turned on and apply again; when config.yml cannot
      be put back (it changed meanwhile, or the save failed) nothing more is run and the message says to run `make fleet-ensure-off`.
      A stopped apply is ended with its whole process group (SIGTERM, then SIGKILL after a minute) before the second one starts.
      `off` stops the timer and the deployed switch even when config.yml cannot be edited; it then fails and says so.
      The repository default stays off.

Exit status: 0 done, 1 a step failed, 2 usage or a refusal before anything changed. Python standard library only.
"""
import argparse
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
CHOICES = ('none', 'mac-setup', 'monitor', 'monitor+mac-setup')
MACHINE_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,40}$')
SWITCH = 'agent_swarm_ensure_enabled'
PLAN_STATES = ('running', 'started', 'missing', 'dead', 'blocked')
MAX_FILES = 500
MAX_BYTES = 1 << 20


class Refusal(Exception):
    """Something is wrong before any change: exit 2."""


class StepFailed(Exception):
    """A step ran and failed: exit 1."""


def home_dir(home=None):
    return Path(home) if home else Path(os.environ['HOME'])


def swarm_tool(home):
    """The installed agent-swarm (what the agents_swarm chunk puts in ~/.local/bin)."""
    installed = home / '.local/bin/agent-swarm'
    if installed.is_file() and os.access(installed, os.X_OK):
        return [str(installed)]
    raise Refusal('install agent-swarm first: make apply CHUNK=agents_swarm NOSUDO=1 NOKEY=1')


def clean_env():
    return {k: v for k, v in os.environ.items() if k != 'AGENT_START_DEPTH'}


def plain_tree(folder):
    """Every file under folder, as relative names; refuses links and special files, too many or too large files."""
    names = []
    total = 0
    for base, dirs, files in os.walk(folder, followlinks=False):
        for name in dirs + files:
            path = Path(base) / name
            mode = path.lstat().st_mode
            if stat.S_ISLNK(mode) or not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise Refusal(f'{path} is a link or not a plain file')
            if stat.S_ISREG(mode):
                names.append(path.relative_to(folder).as_posix())
                total += path.lstat().st_size
    if len(names) > MAX_FILES or total > MAX_BYTES * 8:
        raise Refusal(f'{folder} holds too many or too large files')
    return sorted(names)


def choice_folder(home, choice):
    if choice not in CHOICES:
        raise Refusal(f'CHOICE {choice!r} is not one of {", ".join(CHOICES)}')
    folder = home / '.local/state/fleet-staging/swarm-choices' / choice
    if folder.is_symlink() or not folder.is_dir():
        raise Refusal(f'{folder} is missing or not a plain folder: nothing restaged')
    if not (folder / 'swarm.yml').is_file() or (folder / 'swarm.yml').is_symlink():
        raise Refusal(f'{folder}/swarm.yml is missing')
    plain_tree(folder)
    return folder


def validate_choice(home, folder, machine):
    """Run `agent-swarm validate --spec folder`; returns (machine, digest) it reports. Refuses on any failure."""
    result = subprocess.run(swarm_tool(home) + ['validate', '--spec', str(folder)], capture_output=True, text=True,
                            env=clean_env(), timeout=120)
    found = re.search(r'^ok machine=(\S+) digest=([0-9a-f]{64})\b', result.stdout, re.M)
    if result.returncode != 0 or not found:
        tail = (result.stdout + result.stderr).strip().splitlines()[-8:]
        raise Refusal('agent-swarm validate refuses this choice, so nothing is restaged:\n  ' + '\n  '.join(tail))
    if machine and found.group(1) != machine:
        raise Refusal(f'the choice validates for machine {found.group(1)}, not {machine}: run this on {machine}')
    for line in (result.stdout + '\n' + result.stderr).splitlines():
        if line.startswith('warning:'):
            print(line, file=sys.stderr)
    return found.group(1), found.group(2)


class FolderLock:
    def __init__(self, fd):
        self.fd = fd

    def close(self):
        if self.fd is not None:
            os.close(self.fd)  # closing releases the flock
            self.fd = None


def lock_staging(staging, operation='make fleet-agents'):
    """One restage at a time: two would delete each other's working copies. The lock is on the folder itself: a lock file
    could be replaced under its holder, a folder cannot."""
    fd = os.open(staging, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise Refusal(f'another {operation} is running: wait for it')
    return FolderLock(fd)


def private_modes(folder):
    os.chmod(folder, 0o700)
    for base, dirs, files in os.walk(folder, followlinks=False):
        for name in dirs:
            if not (Path(base) / name).is_symlink():
                os.chmod(Path(base) / name, 0o700)
        for name in files:
            if not (Path(base) / name).is_symlink():
                os.chmod(Path(base) / name, 0o600)


def restage(home, folder, machine, validate=None):
    """Copy the choice beside the staged folder, validate THAT copy (so the printed digest is of the staged bytes), then swap by
    rename. Returns (machine, digest). Leftovers of an earlier interrupted swap are tidied first; a missing swarm/ whose old copy
    survives is put back before anything else. The swap leaves swarm/ missing for two renames: do not run make fleet-sign in
    that moment (it refuses and can be run again)."""
    validate = validate or validate_choice
    staging = home / '.local/state/fleet-staging'
    target = staging / 'swarm'
    if staging.is_symlink() or not staging.is_dir():
        raise Refusal(f'{staging} is missing or not a plain folder')
    lock = lock_staging(staging)
    try:
        return restage_locked(staging, target, folder, machine, home, validate)
    finally:
        lock.close()


def restage_locked(staging, target, folder, machine, home, validate):
    leftovers = sorted(staging.glob('swarm.old.*'), key=lambda p: p.lstat().st_mtime)
    if not (target.exists() or target.is_symlink()):
        real = [p for p in leftovers if p.is_dir() and not p.is_symlink()]
        if real:
            os.rename(real[-1], target)  # a swap was cut between its two renames: the newest old spec comes back
            leftovers.remove(real[-1])
    for stale in leftovers + sorted(staging.glob('swarm.new.*')):
        if stale.is_symlink():
            stale.unlink()
        elif stale.is_dir():
            shutil.rmtree(stale, ignore_errors=True)
    new = Path(tempfile.mkdtemp(dir=staging, prefix='swarm.new.'))
    old = staging / f'swarm.old.{os.getpid()}'
    try:
        shutil.copytree(folder, new, symlinks=True, dirs_exist_ok=True)  # a link stays a link, for plain_tree to refuse
        plain_tree(new)
        private_modes(new)
        found = validate(home, new, machine)
        if target.is_symlink():
            target.unlink()  # a link there is replaced, never followed
        elif target.exists():
            os.rename(target, old)
        os.rename(new, target)
    except BaseException:
        shutil.rmtree(new, ignore_errors=True)
        if old.exists() and not target.exists():
            os.rename(old, target)
        raise
    if old.exists():
        shutil.rmtree(old, ignore_errors=True)
    return found


def agents(args, out=print, home=None):
    home = home_dir(home)
    folder = choice_folder(home, args.choice)
    machine, digest = restage(home, folder, args.machine)
    out(f'staged choice {args.choice} for {machine}: digest {digest}')
    last = ('then make fleet-ensure-off (CHOICE=none has no standing agent, so fleet-ensure-on would refuse; off makes sure the timer '
            'starts nothing)' if args.choice == 'none' else 'then make fleet-ensure-on')
    out('next, in this order: make fleet-sign (two touches; it shows the spec and prompts first), '
        'then the make fleet-post-sign line it prints, ' + last)
    return 0


SWITCH_RE = re.compile(r"""^(["']?)agent_swarm_ensure_enabled\1[ \t]*:[ \t]*([^#\r\n]*?)([ \t]*#[^\r\n]*)?(?=\r?$)""", re.M)


def set_switch(text, value):
    """The config.yml text with exactly one top-level `agent_swarm_ensure_enabled: true|false` line holding value, keeping a
    trailing comment and the line ending; the key may be quoted. Refuses a repeated key, a key in any other form (indented, in a
    flow mapping) and a value that is no plain YAML word for true or false (an empty one with the value on the next line
    included): edit those by hand. Off with no key writes nothing."""
    found = list(SWITCH_RE.finditer(text))
    mentions = [line for line in text.splitlines() if SWITCH in line.split('#', 1)[0]]
    if len(mentions) != len(found):
        raise Refusal(f'{SWITCH} appears in config.yml in a form this does not edit (indented or in a flow mapping): fix it by hand')
    if len(found) > 1:
        raise Refusal(f'{SWITCH} appears {len(found)} times in config.yml: keep one and run this again')
    if found and found[0].group(2).strip().strip('"\'').lower() not in ('true', 'false', 'yes', 'no', 'on', 'off'):
        raise Refusal(f'{SWITCH} in config.yml is not plain true or false: fix it by hand')
    word = 'true' if value else 'false'
    if found:
        return SWITCH_RE.sub(lambda m: f'{m.group(1)}{SWITCH}{m.group(1)}: {word}{m.group(3) or ""}', text, count=1)
    if not value:
        return text  # off is the default: nothing to write
    eol = '\r\n' if '\r\n' in text else '\n'
    return text + ('' if text.endswith('\n') or not text else eol) + f'{SWITCH}: {word}{eol}'


def read_config(config):
    if config.is_symlink() or not config.is_file():
        raise Refusal(f'{config} is missing or is a symbolic link')
    try:
        return config.read_bytes().decode('utf-8')  # preserve CRLF
    except UnicodeDecodeError:
        raise Refusal(f'{config} is not valid UTF-8: fix or recreate it') from None


def save_config(config, text):
    fd, tmp = tempfile.mkstemp(dir=config.parent, prefix=config.name + '.fleet-agents.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())  # config.yml has no other copy: a power cut must not leave it empty
        os.chmod(tmp, config.stat().st_mode & 0o777)
        os.replace(tmp, config)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def parsed_config(text):
    """config.yml as the repository's own YAML reader sees it, as a dict. Refuses without PyYAML (the edit is checked against
    what the parser reads, never against the text alone) and for a file that is not one mapping."""
    try:
        import yaml
    except ImportError:
        raise Refusal('PyYAML is not importable here, and the edit is checked with it: run this from the checkout\'s .venv '
                      '(make bootstrap), or edit config.yml by hand')

    class Loader(yaml.SafeLoader):
        pass

    # config.yml marks literal values with `!unsafe`: read any tag as the plain value it wraps (nothing is constructed)
    def tagged(loader, suffix, node):
        if isinstance(node, yaml.MappingNode):
            return loader.construct_mapping(node, deep=True)
        if isinstance(node, yaml.SequenceNode):
            return loader.construct_sequence(node, deep=True)
        return loader.construct_scalar(node)

    Loader.add_multi_constructor('!', tagged)
    try:
        data = yaml.load(text, Loader=Loader)  # noqa: S506 (SafeLoader subclass)
    except (yaml.YAMLError, ValueError, AttributeError, OverflowError, RecursionError):
        # PyYAML's constructors can also fail on impossible dates or malformed explicit tags.
        raise Refusal('config.yml is not valid YAML: fix it first') from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise Refusal('config.yml is not one mapping: fix it first')
    return data


def same_config(before, after):
    try:
        return before == after
    except RecursionError:  # a YAML alias can refer to its own list
        raise Refusal('config.yml contains a recursive value: fix it first') from None


def parsed_switch(text):
    """The switch as the parser reads it: True, False, anything else it holds, or None when unset."""
    return parsed_config(text).get(SWITCH)


def write_config(config, value):
    """Sets the switch; returns (the text it replaced, the text it wrote), or (None, None) when nothing changed. With PyYAML
    (required) the parsed result must hold the wanted value and every other value unchanged, whatever form the key had."""
    old = read_config(config)
    new = set_switch(old, value)
    before, after = parsed_config(old), parsed_config(new)  # also when nothing changes: a key the text edit cannot see still counts
    seen = after.get(SWITCH)
    if not (seen is True if value else seen is False or SWITCH not in after):  # a key set to null is present
        raise Refusal(f'config.yml would still read {SWITCH}: {seen!r} after the edit: fix the key by hand')
    before.pop(SWITCH, None)
    after.pop(SWITCH, None)
    if not same_config(before, after):
        raise Refusal('the edit would change another value in config.yml (a multi-line string holding the switch line?): do it by hand')
    if new == old:
        return None, None
    with closing(lock_staging(config.parent, 'config.yml edit')):
        if read_config(config) != old:
            raise Refusal('config.yml changed during the edit: review it and retry')
        save_config(config, new)
    return old, new


def put_back(config, before, written):
    """Undo this run's edit after a failed apply, unless config.yml changed meanwhile (then it is left alone and said so).
    Returns (what to say, restored): restored is True only when the file was written back as it was (a failed save, a changed file or a
    stop leaves it False). The compare and the replace
    are not one step: a save by hand in that instant is lost (a window of microseconds, in a run the owner started and is watching)."""
    try:
        with closing(lock_staging(config.parent, 'config.yml edit')):
            if read_config(config) == written:
                save_config(config, before)
                return 'config.yml is put back as it was', True
    except (OSError, Refusal):
        pass
    except KeyboardInterrupt:
        return f'stopped while config.yml was put back: check {SWITCH} in it', False
    return f'config.yml was left alone (it changed meanwhile, or could not be written): check {SWITCH} in it', False


def stop_signals():
    """SIGTERM and SIGHUP end the run the way ctrl-C does, so the way back below runs. A signal that was ignored on entry (nohup)
    stays ignored. Returns what to restore (nothing off the main thread)."""
    def stop(signum, _frame):
        raise KeyboardInterrupt(f'signal {signum}')
    done = []
    try:
        for sig in (signal.SIGTERM, signal.SIGHUP):
            if signal.getsignal(sig) != signal.SIG_IGN:
                done.append((sig, signal.signal(sig, stop)))
    except ValueError:
        pass
    return done


GROUP_WAIT = 60  # seconds a stopped apply's process group gets after SIGTERM, before SIGKILL


def group_gone(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def stop_group(proc):
    """Ends the apply and everything it started (make, ansible and its children share one process group): SIGTERM, up to GROUP_WAIT
    seconds, then SIGKILL. Returns only when no process of the group is left, so a second apply never runs beside the first. Another
    stop signal while this waits is ignored: the group is dealt with first."""
    pgid = proc.pid
    for sig, wait in ((signal.SIGTERM, GROUP_WAIT), (signal.SIGKILL, 10)):
        deadline = time.monotonic() + wait
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            pass
        while time.monotonic() < deadline:
            try:
                proc.poll()  # reaps the leader: a zombie leader keeps the group alive for killpg
                if group_gone(pgid):
                    return
                time.sleep(0.1)
            except KeyboardInterrupt:
                pass


def run_apply(make, root):
    """The agents_swarm apply: True when it succeeded. A failure to start it, or a stop (ctrl-C, SIGTERM, SIGHUP), is a failure, and a
    stop ends the apply's whole process group and waits for it first (ansible keeps running when only make is killed)."""
    try:
        proc = subprocess.Popen([make, 'apply', 'CHUNK=agents_swarm', 'NOSUDO=1', 'NOKEY=1'], cwd=root, process_group=0,
                                stdin=subprocess.DEVNULL)
    except OSError:
        return False
    try:
        return proc.wait() == 0
    except BaseException:  # KeyboardInterrupt, from the keyboard or the handlers above
        stop_group(proc)
        return False


def applied_digest(home):
    """The digest of the applied, verified spec (`agent-swarm status --json`), or None when there is none or it does not verify."""
    try:
        result = subprocess.run(swarm_tool(home) + ['status', '--json'], capture_output=True, text=True, env=clean_env(), timeout=120)
        data = json.loads(result.stdout.strip().splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None
    if not isinstance(data, dict):  # valid JSON that is not an object (`[]`, `null`, a string): no verified applied spec
        return None
    digest = data.get('applied')
    if (result.returncode != 0 or data.get('verified') is not True or not isinstance(digest, str)
            or not re.fullmatch(r'[0-9a-f]{64}', digest)):
        return None
    return digest


def handover(data):
    issues = []
    for row in data['agents']:
        why = str(row.get('why', ''))
        if row['state'] == 'blocked':
            issues.append(f"{row['name']} is blocked ({row.get('session')}): {why}")
        elif why.startswith('runs an older definition'):
            issues.append(f"{row['name']} is outdated: agentd stop {row['name']}")
    if data.get('reasons', {}).get('outdated') and not issues:
        issues.append('outdated sessions: check agent-swarm ensure --plan')
    for row in data.get('dropped', []):
        issues.append(f"{row['name']} was dropped: agent-start stop {row['session']}")
    return issues


def plan_is_clean(home, on=False, expect=None, need_start=False):
    """`agent-swarm ensure --plan --json` for the applied spec: (clean, why). Fails closed on any shape it does not know. With on=True
    (after the switch was applied) the plan must say `ok` with `enabled` and `start_possible` both explicitly true: a `disabled`
    result, a plan without those fields (an agent-swarm that cannot say whether a start is possible), or one that says false (a damaged
    start ledger, or the day's starts used) is not a pass. With expect (the digest read before the change) the plan is asked to
    refuse any other applied spec (--expect-applied). need_start (the check before the switch is touched) requires the `start_possible`
    field to be present at all, so an agent-swarm that predates it is refused before any edit, not after the timer was turned on."""
    argv = swarm_tool(home) + ['ensure', '--plan', '--json'] + (['--expect-applied', expect] if expect else [])
    result = subprocess.run(argv, capture_output=True, text=True, env=clean_env(), timeout=120)
    try:
        data = json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return False, 'agent-swarm ensure --plan printed no result: ' + (result.stderr.strip()[-200:] or 'nothing')
    rows = data.get('agents') if isinstance(data, dict) else None
    if not isinstance(rows, list) or not all(isinstance(r, dict) and isinstance(r.get('name'), str) and
                                             isinstance(r.get('state'), str) for r in rows):
        return False, 'agent-swarm ensure --plan printed a result this does not understand'
    # every agent that something holds up, first: a blocked one alone makes the plan exit 1, which does not say what to end
    try:
        held = handover(data)
    except (TypeError, KeyError, AttributeError):
        return False, 'invalid handover records in ensure plan'
    if on or need_start:
        held.extend(f"{row['name']} {row['why']}" for row in rows if str(row.get('why')).startswith('cannot start'))
    if held:  # one agent is enough for start_possible to be false after the apply
        return False, '\n  '.join(held)
    if result.returncode != 0 or data.get('result') not in ('ok', 'disabled'):
        return False, f"agent-swarm ensure --plan: {data.get('result')} (exit {result.returncode})"
    if any(row['state'] not in PLAN_STATES for row in rows):
        return False, 'agent-swarm ensure --plan printed a state this does not know'
    if on:
        if data.get('result') != 'ok':
            return False, f"the plan says {data.get('result')}, not ok: ensure is not on"
        for key in ('enabled', 'start_possible'):
            if data.get(key) is not True:
                return False, f'the plan says {key} is {data.get(key)!r} (it must be true): no missing agent would be started'
    if not rows:
        return False, 'the applied spec has no standing agent (keepalive: true) for this machine: nothing to ensure'
    if need_start and 'start_possible' not in data:
        return False, ('this agent-swarm cannot say whether a start is possible (its plan has no start_possible field), so ensure-on '
                       'cannot succeed until that change is in (the swarm-team pull request)')
    gone = signed_out(home, rows) if need_start else []
    if gone:
        return False, (f'signed out here: {", ".join(gone)}. An agent gets 3 starts a day and one that meets a login screen uses them up, '
                       f'so sign in first (relogin {" ".join(gone)}), then run this again')
    names = ', '.join(f"{row['name']} {row['state']}" for row in rows)
    return True, f"{data.get('spec')} standing, {data.get('running')} running, {data.get('missing')} missing: {names}"


LOGIN_OF_PAIR = {'claude/personal': 'claude', 'claude/personal2': 'claude-personal2', 'claude/work': 'gcloud-adc',
                 'codex/work': 'codex-work', 'codex/personal': 'codex-personal', 'codex/personal2': 'codex-personal2',
                 'agy/personal': 'agy', 'agy/personal2': 'agy-personal2'}  # names of group_vars/all/logins.yml


def signed_out(home, rows):
    """The logins (their `relogin` names) that the standing agents not running yet need and `logins --json` says are gone. An answer
    that cannot be read, or a login it cannot tell about, refuses nothing: the plan and the timer's own limits still hold."""
    want = {LOGIN_OF_PAIR.get(row.get('pair')) for row in rows if row['state'] not in ('running', 'started')} - {None}
    tool = home / '.local/bin/logins'
    if not want or not tool.is_file():
        return []
    try:
        result = subprocess.run([str(tool), '--json'], capture_output=True, text=True, env=clean_env(), timeout=180,
                                stdin=subprocess.DEVNULL)
        entries = json.loads(result.stdout)['logins']
        return sorted(e['name'] for e in entries if e.get('name') in want and e.get('state') == 'missing')
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        return []


def git_out(root, *argv):
    """git in the checkout, with no GIT_* variable from the caller (GIT_WORK_TREE could point at another tree) and no fsmonitor."""
    env = {k: v for k, v in clean_env().items() if not k.startswith('GIT_')}
    result = subprocess.run(['git', '-C', str(root), '-c', 'core.fsmonitor=false', '--no-optional-locks', *argv], capture_output=True,
                            text=True, env=env, timeout=60)
    return result.returncode, result.stdout.strip()


def without_toolbox_lock(root, status):
    """`git status --porcelain` without the line for toolbox/ when it holds only the empty migrate.lock that Fedora's toolbox leaves
    in the working directory (the apply tree check in parse-config.py allows exactly that and nothing else)."""
    directory = Path(root) / 'toolbox'
    try:
        only = stat.S_ISDIR(os.lstat(directory).st_mode) and os.listdir(directory) == ['migrate.lock']
        lock = os.lstat(directory / 'migrate.lock') if only else None
    except OSError:
        return status
    if lock is None or not stat.S_ISREG(lock.st_mode) or lock.st_size != 0:
        return status
    return '\n'.join(line for line in status.splitlines() if line != '?? toolbox/')


def checkout_state(root):
    """The apply deploys this checkout: it must be clean (config.yml is ignored) and hold nothing its upstream lacks."""
    code, dirty = git_out(root, 'status', '--porcelain')
    dirty = without_toolbox_lock(root, dirty)
    if code != 0:
        raise Refusal(f'{root} is not a git checkout that git can read')
    if dirty:
        raise Refusal(f'{root} has uncommitted changes: commit or discard them first, so the apply deploys what was reviewed')
    code, ahead = git_out(root, 'rev-list', '--count', '@{upstream}..HEAD')
    if code != 0:
        raise Refusal(f'{root} has no upstream branch to compare with: check out a pushed branch (make pull)')
    if ahead != '0':
        raise Refusal(f'{root} is {ahead} commit(s) ahead of its upstream: push or drop them first')


def call(*argv):
    """The exit code of a service manager command, None when it could not run."""
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, env=clean_env(), timeout=60).returncode
    except (OSError, subprocess.SubprocessError):
        return None


# The role's directory, and the one it used before (roles/common/tasks/launchd-setup.yml)
LAUNCHD_DIRS = ('.local/share/laptop-setup/launchd', 'Library/LaunchAgents')


def ensure_plists(home):
    return [p for d in LAUNCHD_DIRS for p in (home / d).glob('com.*.claude-agent-swarm-ensure.plist')]


def timer_active(home):
    """Whether the ensure timer is loaded and running: the role's enable task ignores its own failure."""
    if sys.platform != 'darwin':
        return call('systemctl', '--user', 'is-active', 'agent-swarm-ensure.timer') == 0
    plists = ensure_plists(home)
    return bool(plists) and all(call('launchctl', 'print', f'gui/{os.getuid()}/{p.stem}') == 0 for p in plists)


def mac_jobs(home):
    """The ensure job's labels: of the plists, and of jobs still loaded whose plist is gone. None when launchd cannot be asked."""
    try:
        result = subprocess.run(['launchctl', 'list'], stdin=subprocess.DEVNULL, capture_output=True, text=True, env=clean_env(),
                                timeout=60, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    labels = {line.split()[-1] for line in result.stdout.splitlines() if line.split()}
    labels = {label for label in labels if label.startswith('com.') and label.endswith('.claude-agent-swarm-ensure')}
    return sorted(labels | {p.stem for p in ensure_plists(home)})


def unloaded(job):
    """Boots the job out. False when launchd cannot show that it is gone."""
    status = call('launchctl', 'bootout', job)
    if status == 0:
        return True
    # 36: launchd is still ending the job, which can take its ExitTimeOut
    deadline = time.monotonic() + (70 if status == 36 else 0)
    # launchctl print exits 113 for "no such service" and 112 for "no such domain": any other result cannot show it is gone
    while call('launchctl', 'print', job) not in (112, 113):
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)
    return True


def stop_timer(home):
    """Stops the ensure timer without an apply, as the role's off tasks do. False when it may still be running."""
    if sys.platform != 'darwin':
        if not (home / '.config/systemd/user/agent-swarm-ensure.timer').exists():  # a timer can stay loaded after its file
            # 3 inactive, 4 no such unit: any other failure (no user manager to ask, say) proves nothing
            return call('systemctl', '--user', 'is-active', 'agent-swarm-ensure.timer') in (3, 4)
        return call('systemctl', '--user', 'disable', '--now', 'agent-swarm-ensure.timer') == 0
    jobs = mac_jobs(home)
    if jobs is None:
        return False
    for label in jobs:
        job = f'gui/{os.getuid()}/{label}'
        plists = [home / directory / f'{label}.plist' for directory in LAUNCHD_DIRS]
        plists = [plist for plist in plists if plist.exists()]
        for plist in plists:  # aside first: the launcher cannot load it again once booted out
            plist.replace(f'{plist}.off')
        gone = False
        try:
            gone = unloaded(job)
        finally:  # an interrupted wait must not leave the plist aside
            if not gone:
                for plist in plists:
                    Path(f'{plist}.off').replace(plist)
        if not gone:
            return False
        for plist in plists:
            Path(f'{plist}.off').unlink()
    return True


def settings_off(home):
    """The deployed switch too, which agent-swarm reads: else a manual `agent-swarm ensure` or `agentd start` still starts."""
    path = home / '.local/libexec/agent-swarm/settings.json'
    if not path.is_file():
        return
    try:
        data = json.loads(path.read_text())
        data['ensure_enabled'] = False
        save_config(path, json.dumps(data, indent=4, sort_keys=True) + '\n')
    except (OSError, ValueError, TypeError) as err:
        raise StepFailed(f'could not switch ensure off in {path}: {err}') from None


def off_without_apply(home, config, why, out):
    """The off switch of a checkout that must not be deployed, or whose apply failed: config.yml says false, then what is deployed is switched off."""
    out(why)
    failed = []  # every step is tried: one file that cannot be edited must not leave the timer starting agents
    try:
        if config.is_file() or config.is_symlink():
            write_config(config, False)
    except (Refusal, OSError, ValueError, RecursionError) as err:
        failed.append(f'config.yml not changed ({err}), so a later apply of agents_swarm can switch it on again')
    try:
        settings_off(home)
    except (StepFailed, OSError, ValueError, RecursionError) as err:
        failed.append(str(err))
    try:
        if not stop_timer(home):
            failed.append('could not stop the agent-swarm ensure timer: stop it by hand')
    except (OSError, ValueError, subprocess.SubprocessError, StepFailed) as err:
        failed.append(f'could not stop the agent-swarm ensure timer: {err}')
    if failed:
        raise StepFailed(f'{"; ".join(failed)}; then run `make fleet-ensure-off` again')
    out(f'done: the ensure timer is stopped and {SWITCH} is off; `make apply CHUNK=agents_swarm` on a clean checkout removes its files')
    return 0


def ensure(args, out=print, home=None, root=None, make='make'):
    home = home_dir(home)
    root = Path(root) if root else ROOT
    if args.state == 'on':
        with closing(lock_staging(home, 'fleet-sign or fleet-ensure-on')):
            return set_ensure(home, root, True, make, out)
    return set_ensure(home, root, False, make, out)


def set_ensure(home, root, value, make, out):
    config = root / 'config.yml'
    try:
        checkout_state(root)
    except (Refusal, OSError, ValueError, subprocess.SubprocessError) as err:
        if value:
            raise
        return off_without_apply(home, config, f'{err}; nothing is applied from it', out)
    expect = None
    if value:
        clean, why = plan_is_clean(home, need_start=True)
        if not clean:
            known = any(word in why for word in ('start_possible', 'cannot start', 'is blocked', 'relogin'))
            raise Refusal(f'{why}: config.yml is not changed' + ('' if known else '; apply a signed spec with standing agents first'))
        expect = applied_digest(home)
        if expect is None:
            raise Refusal('agent-swarm status does not show a verified applied spec: config.yml is not changed; apply a signed spec first')
        out(f'ensure plan is clean ({why}); applied spec {expect[:12]}')
    out(f'config.yml: {config}')
    before = written = None
    restore = stop_signals()
    problem = None
    try:
        try:
            if value or config.is_file() or config.is_symlink():
                before, written = write_config(config, value)
                out(f'{SWITCH}: {"true" if value else "false"} in config.yml' + ('' if before is not None else ' (already so)'))
            else:
                out(f'no config.yml: {SWITCH} is already off; applying so the timer goes')
            if not run_apply(make, root):
                raise StepFailed('make apply CHUNK=agents_swarm NOSUDO=1 NOKEY=1 failed or was stopped')
            if value:
                if not timer_active(home):
                    raise StepFailed('the ensure timer is not running (read the apply output above)')
                clean, why = plan_is_clean(home, on=True, expect=expect)  # the one plan checked is the one shown below
                if not clean:
                    raise StepFailed(f'the ensure plan does not show ensure working ({why})')
                out(f'ensure plan after the apply: {why}')
        except Refusal as err:
            if value:
                raise  # nothing of this run was written
            problem = str(err)
        except StepFailed as err:
            problem = str(err)
        except BaseException as err:  # a timeout, a missing tool, ctrl-C or SIGTERM after the edit began: the same way back
            problem = f'stopped ({str(err) or "ctrl-C"})' if isinstance(err, KeyboardInterrupt) else (
                f'the plan could not be read: {type(err).__name__}')
        if problem is not None:  # the stop handlers stay until the way back is done
            try:
                if not value:  # off must work when the apply does not: what is deployed is switched off all the same
                    return off_without_apply(home, config, problem, out)
                said = way_back(make, root, config, before, written, problem)
            except KeyboardInterrupt:
                said = f'{problem}: stopped again on the way back; check {SWITCH} in config.yml and run `make fleet-ensure-off`'
            raise StepFailed(said)
    finally:
        for sig, handler in restore:
            signal.signal(sig, handler)
    out('done: ' + ('the ensure timer starts missing standing agents (each at most 3 starts a day in one boot, 12 across boots)' if value
                    else 'ensure is off: nothing is started'))
    return 0


def way_back(make, root, config, before, written, headline):
    """The message for a step of `on` that failed or was stopped after config.yml may have been edited: the edit is taken back
    and the timer applied again, unless the file could not be put back (then nothing more is run and the owner is told how to be sure)."""
    off = 'run `make fleet-ensure-off` so the switch and the timer are both off'
    if before is None:
        return f'{headline}: the switch was already on or the edit was not finished; {off}, and look at `agent-swarm ensure --plan`'
    what, restored = put_back(config, before, written)
    if not restored:
        return f'{headline}: {what}; no second apply was run; {off}'
    if run_apply(make, root):
        return f'{headline}: {what} and applied again, so the timer follows the switch put back; look at `agent-swarm ensure --plan`'
    return f'{headline}: {what}, but the second apply failed or was stopped; {off}'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='command', required=True)
    one = sub.add_parser('agents')
    one.add_argument('--choice', required=True)
    one.add_argument('--machine', default='')
    two = sub.add_parser('ensure')
    two.add_argument('state', choices=('on', 'off'))
    args = parser.parse_args(argv)
    try:
        if args.command == 'agents':
            if args.machine and not MACHINE_RE.match(args.machine):
                raise Refusal(f'MACHINE {args.machine!r} is not a plain name')
            return agents(args)
        return ensure(args)
    except Refusal as err:
        print(f'refused: {err}', file=sys.stderr)
        return 2
    except StepFailed as err:
        print(f'failed: {err}', file=sys.stderr)
        return 1
    except (OSError, subprocess.SubprocessError) as err:
        print(f'failed: {err}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
