#!/usr/bin/env python3
"""One-shot check, run on a machine right after `make fleet-sign` (docs/delegate-cron.md): did the signatures take, and does the
machine now run what the owner was shown? No sudo, no touch; it signs, applies, clears and starts nothing unless --run TASK is
given. The scheduler's own `check` and `plan` may (re)create its state folders and fix their modes, as its timer's tick does.

    python3 scripts/accept-post-sign.py --expect-catalog SHA256 --expect-swarm DIGEST [--run TASK]

Both values are what `make fleet-sign` showed the owner before the `yes`: the catalog's sha256 and the swarm's signing digest (the
swarm.yml file's sha256 is refused: it leaves out the prompts the spec names).

  catalog   the installed catalog.yml has the shown sha256 (and no `@NAME@` placeholder); every prompt equals its staged copy
            (the catalog itself may differ from raw staging: fleet-sign raises the generation);
            `stage-delegate-cron.py --check` finds nothing different from the repository (and the staged folder equals what it renders:
            a hand-edited staging is a FAIL)
  trust     catalog.yml.sig exists, `delegate-cron verify` exits 0 for that sha256, `status --json` says trust ok, not paused, no
            stopped task, the catalog's task ids, and two ticks made after the signature (a tick that began before it may have judged
            the old catalog; it waits up to 4 minutes for the timer's)
  check     `delegate-cron check` prints something, has no FAIL and no WARN (confine present, delegate flags, the timer's last tick), and
            a PASS line for the DELEGATE_SCHEDULED probe of `delegate run` and of `delegate pick` (an engine without the probe fails)
  plan      `delegate-cron plan` lists every catalog task
  timers    the delegate-cron and delegate-cron-watch timers are loaded (systemd user timers; launchd jobs on macOS), and the
            agent-swarm-ensure timer when `ensure --plan` says the switch is on
  watcher   no open to-do of this machine's list has an id naming delegate-cron (an open fleet-sign one is listed, to close once this
            passes); a SKIP while the catalog is not trusted (status failed), as is the burner check
  swarm     `agent-swarm verify` exits 0 and its digest is the shown one, `status --json` has that digest applied and verified, every
            staged swarm file equals its installed copy (the installed signature and state files are not compared) and
            `agent-swarm ensure --plan --expect-applied DIGEST` answers `ok` or `disabled` (never `no-snapshot`; it starts nothing)
  burner    macOS only: the lapse burner job is gone (the catalog's filler replaces it)
  run       with --run TASK, and only when everything above passed (no FAIL, no SKIP): one real `delegate-cron run TASK` (spends quota), then the
            timer's harvest is waited for (status is only read); its outcome must be ok

Exit: 0 all passed, 1 a check failed, 3 none failed but something was skipped.
"""
import argparse
import hashlib
import json
import os
import re
import runpy
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
REPO = Path(__file__).resolve().parent.parent
RESULTS = []
TICK_WAIT = 240  # seconds: the timer ticks every minute
SETTLED = 600  # a tick this long after the signature began after it: one tick of at most about 5 minutes ended before
HEX64 = re.compile(r'[0-9a-f]{64}\Z')
CHECK_TIMEOUT = 900  # seconds for `delegate-cron check`: several cold folder classifications on a busy machine (5 at 180 s each)


def report(status, check, detail):
    RESULTS.append(status)
    print('%-5s %-18s %s' % (status, check, detail), flush=True)


def run(argv, timeout=120, data=False):
    """(exit code, output); data: stdout alone, for JSON a warning on stderr must not spoil."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, '%s: %s' % (argv[0], type(exc).__name__)
    return done.returncode, (done.stdout if data else done.stdout + done.stderr).strip()


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def tree(root):
    """{relative path: sha256} of every file under root; a file that cannot be read counts as different."""
    root, found = Path(root), {}
    for p in sorted(root.rglob('*')):
        if p.is_file() and not p.is_symlink():
            try:
                found[str(p.relative_to(root))] = sha256(p)
            except OSError as exc:
                found[str(p.relative_to(root))] = 'unreadable: %s' % p  # the path differs per tree: two unreadable copies never match
    return found


def task_ids(text):
    """The catalog's task ids: parsed with PyYAML when it is there, else read from the `- id:` lines of the tasks list."""
    try:
        import yaml
        data = yaml.safe_load(text)
        return [t['id'] for t in data.get('tasks') or []]
    except Exception:  # no PyYAML, or a catalog it cannot read: the lines below are what the staged catalogs look like
        return re.findall(r'^\s*-\s+id:\s*(\S+)', text, re.M)


def same_but_generation(staged, installed):
    """Only fleet-sign raising the generation may change the staged bytes."""
    if staged == installed:
        return True
    gen = re.compile(rb'(?m)^generation:[ \t]*(\d{1,9})(?!\d)')
    old, new = gen.search(staged), gen.search(installed)
    return (old is not None and new is not None and int(old[1]) < int(new[1])
            and gen.sub(b'generation: ' + new[1], staged, count=1) == installed)


def check_catalog(cat_dir, stage_dir, expect):
    """-> (installed catalog sha256, its task ids) or (None, None)."""
    installed, staged = cat_dir / 'catalog.yml', stage_dir / 'catalog.yml'
    if not installed.is_file():
        report('FAIL', 'catalog', '%s is missing' % installed)
        return None, None
    try:
        raw = installed.read_bytes()
        have, text = hashlib.sha256(raw).hexdigest(), raw.decode(errors='replace')
        staged_raw = staged.read_bytes() if staged.is_file() else None
    except OSError as exc:
        report('FAIL', 'catalog', 'cannot read %s or its staged copy: %s' % (installed, type(exc).__name__))
        return None, None
    matches = staged_raw is not None and same_but_generation(staged_raw, raw)
    if have != expect:
        report('FAIL', 'catalog sha256', 'installed %s, the owner was shown %s' % (have, expect))
    elif matches and staged_raw != raw:
        report('PASS', 'catalog sha256', '%s (raw staging differs: the generation fleet-sign sets)' % have)
    else:
        report('PASS', 'catalog sha256', have)
    if re.search(r'@[A-Z_]+@', text):
        report('FAIL', 'catalog placeholders', 'an @NAME@ placeholder is left in the installed catalog')
    want, got = tree(stage_dir / 'prompts'), tree(cat_dir / 'prompts')
    if not want:
        report('FAIL', 'catalog prompts', 'no staged prompts under %s: nothing to compare' % stage_dir)
    elif want == got:
        report('PASS', 'catalog prompts', '%d prompt file(s) equal their staged copies' % len(got))
    else:
        bad = sorted(set(want) ^ set(got) | {n for n in want.keys() & got.keys() if want[n] != got[n]})
        report('FAIL', 'catalog prompts', '%d differ from staged: %s' % (len(bad), ', '.join(bad[:4])))
    if staged_raw is None:
        report('FAIL', 'catalog vs staged', 'no staged catalog.yml to compare with')
    elif matches:
        report('PASS', 'catalog vs staged', 'installed equals staged (the generation aside)')
    else:
        report('FAIL', 'catalog vs staged', 'installed catalog.yml must equal staging or differ only by a generation increase')
    code, out = run([sys.executable, '-I', str(REPO / 'scripts/stage-delegate-cron.py'), '--check', '--dir', str(stage_dir)])
    # the staged folder is what the stager renders (a placeholder it writes is in the render too): any difference means staging was
    # edited by hand, or is stale
    lines = out.splitlines()
    ok = code == 0 and not out.strip()
    report('PASS' if ok else 'FAIL', 'staged vs repo', 'the staged files equal what the repository renders' if ok else
           'staging differs from what the repository renders (hand-edited or stale?): %s' % (lines or ['exit %d, no output' % code])[0][:120])
    code, out = run([sys.executable, '-I', str(REPO / 'scripts/stage-delegate-cron.py'), '--check'])
    # the stager renders at the installed generation, so the bump fleet-sign made is no difference: any line is a real one
    rest = out.splitlines()
    good = code == 0 and not out.strip()
    report('PASS' if good else 'FAIL', 'catalog vs repo', 'installed equals the repository (the generation aside)' if good
           else (rest or ['exit %d, no output' % code])[0][:150] + (' (+%d more)' % (len(rest) - 1) if len(rest) > 1 else ''))
    return have, task_ids(text)


def check_trust(cat_dir, have, ids):
    """-> True when the status check passed (a tick since the signature has prepared the scheduler's folders)."""
    sig = cat_dir / 'catalog.yml.sig'
    if sig.is_file():
        report('PASS', 'signature file', 'catalog.yml.sig present')
    else:
        report('FAIL', 'signature file', 'no catalog.yml.sig: `make fleet-sign` has not signed this machine')
    code, out = run(['delegate-cron', 'verify'])
    if code == 0 and have and have in out:
        report('PASS', 'verify', out.splitlines()[-1][:150])
    else:
        report('FAIL', 'verify', 'exit %d: %s' % (code, out.splitlines()[0][:150] if out else 'no output'))
    signed_at = sig.stat().st_mtime if sig.is_file() else 0
    deadline, seen = time.time() + TICK_WAIT, set()
    while True:
        # A tick records its time even when it rejected the catalog, and one that began before the signature was installed can end
        # after it: only the second tick since the signature surely judged the signed catalog (a lone tick long after it did too).
        code, out = run(['delegate-cron', 'status', '--json'], data=True)
        try:
            data = json.loads(out)
        except ValueError:
            data = None
        if code != 0 or not isinstance(data, dict) or not isinstance(data.get('tasks'), dict):
            report('FAIL', 'status', 'no usable status JSON (exit %d): %s%s' % (code, out[:150], '' if sig.is_file() else ' (and no signature file)'))
            return False
        tick = data.get('last_tick')
        if not isinstance(tick, (int, float)) or tick > time.time() + 120:  # a time in the future proves no tick
            tick = None
        if tick and tick >= signed_at:
            seen.add(tick)
        if (len(seen) >= 2 or (tick and tick - signed_at > SETTLED)) and time.time() - (tick or 0) <= 180:
            break
        if time.time() > deadline:
            break
        time.sleep(5)
    problems = []
    if not sig.is_file():
        problems.append('no signature file: nothing was signed')
    if data.get('trust') != 'ok':
        problems.append('trust: %s' % str(data.get('trust'))[:100])
    if data.get('paused') or data.get('paused_elastic'):
        problems.append('paused')
    elastic = data.get('elastic')
    if isinstance(elastic, dict) and elastic.get('off'):
        problems.append('elastic is off (no usable pick, or it stopped)')
    rows = data.get('tasks', {})
    problems += ['%s STOPPED: %s' % (t, v['stopped']) for t, v in rows.items() if isinstance(v, dict) and v.get('stopped')]
    problems += ['%s: no status row' % t for t, v in rows.items() if not isinstance(v, dict)]
    if data.get('trust') == 'ok' and ids is not None and set(data.get('tasks', {})) != set(ids):
        problems.append('tasks %s, catalog %s' % (sorted(data.get('tasks', {})), sorted(ids)))
    if not tick:
        problems.append('no tick yet')
    elif not sig.is_file():
        pass
    elif tick < signed_at:
        problems.append('no tick since the signature (last %d s before it): is the timer running?' % (signed_at - tick))
    elif len(seen) < 2 and tick - signed_at <= SETTLED:
        problems.append('only one tick since the signature (it may have judged the old catalog): run this again in a few minutes')
    elif time.time() - tick > 180:
        problems.append('last tick %d s ago' % (time.time() - tick))
    report('FAIL' if problems else 'PASS', 'status', '; '.join(problems) if problems else
           'trust ok, %d task(s), not paused, none stopped, ticked %d s ago, after the signature' % (len(ids or []), time.time() - tick))
    return not problems


def check_delegate_cron(ready):
    if not ready:
        report('FAIL', 'check', 'not run: status failed, and `check` would make the scheduler\'s folders its timer has not')
        return
    # the folder classifier may take up to delegate-cron's CLASSIFY_TIMEOUT (180 s) for each checkout the catalog names
    code, out = run(['delegate-cron', 'check'], timeout=CHECK_TIMEOUT)
    lines = out.splitlines()
    bad = [line for line in lines if line.startswith(('FAIL', 'WARN'))]
    if not lines:
        bad.append('FAIL  no output: a check that says nothing proves nothing')
    # the account rule: a delegate that ignores DELEGATE_SCHEDULED could use another person's account, so each of the two calls must
    # show its PASS line (an engine too old to print it fails here); a FAIL or WARN one is caught above
    for call in ('run', 'pick'):
        if not any(re.match(r'PASS\s+delegate %s knows DELEGATE_SCHEDULED\b' % call, l) for l in lines):
            bad.append('FAIL  no PASS line for the DELEGATE_SCHEDULED probe of `delegate %s`' % call)
    # a failed command (a timeout is exit 127 with `delegate-cron: TimeoutExpired`) may print no FAIL or WARN line, and the missing
    # probe lines above hide it when it prints nothing: say why first
    if code:
        bad.insert(0, 'exit %d: %s' % (code, lines[-1] if lines else 'no output'))
    report('FAIL' if code or bad else 'PASS', 'check', ' | '.join(line[:110] for line in bad[:3]) if bad
           else '%d lines, no FAIL or WARN' % len(lines))


def check_plan(ids, ready, have=None):
    if ids is None:
        report('FAIL', 'plan', 'no catalog to compare with')
        return
    if not ready:
        report('FAIL', 'plan', 'not run: status failed, and `plan` would make the scheduler\'s folders its timer has not')
        return
    code, out = run(['delegate-cron', 'plan'])
    missing = [i for i in ids if not re.search(r'^\s*%s\s' % re.escape(i), out, re.M)]
    # the plan names the catalog it read (the first 12 digits): task ids alone would pass another catalog with the same ids
    shown = re.search(r'catalog sha256 ([0-9a-f]{12})\b', out)
    other = have and (not shown or not have.startswith(shown.group(1)))
    report('FAIL' if code or missing or other else 'PASS', 'plan',
           'exit %d, no row for %s' % (code, ', '.join(missing[:4])) if code or missing
           else 'the plan reads %s, not the installed catalog %s' % (shown.group(1) if shown else 'no catalog', have[:12]) if other
           else 'every catalog task has a row in the plan (%d)' % len(ids))


def launchd_loaded(label):
    """True (loaded) or False (exit 113, not found) for one launchd job of this user; None when launchctl cannot answer."""
    code, out = run(['launchctl', 'print', 'gui/%d/%s' % (os.getuid(), label)])
    if code in (0, 113):  # 113: "could not find service"; any other failure (permission, no gui domain) proves nothing
        return code == 0
    return None


def check_timers(ensure_on):
    """The scheduler's two timers, and the swarm's ensure timer when the ensure switch is on (it is not installed while it is off)."""
    names = ['delegate-cron', 'delegate-cron-watch'] + (['agent-swarm-ensure'] if ensure_on else [])
    if sys.platform == 'darwin':
        states = {n: launchd_loaded('com.laptop-setup.' + n) for n in names if n != 'agent-swarm-ensure'}
        missing = {n for n, v in states.items() if v is False}
        if ensure_on:  # its label carries the owner's GitHub name: com.<user>.claude-agent-swarm-ensure
            code, out = run(['launchctl', 'list'], data=True)
            if code != 0:
                states['agent-swarm-ensure'] = None
            elif not re.search(r'^(?:\d+|-)[ \t]+-?\d+[ \t]+com\.[\w.-]+\.claude-agent-swarm-ensure$', out, re.M):
                missing.add('agent-swarm-ensure')
        if None in states.values():
            report('FAIL', 'timers', 'launchctl cannot be run: the jobs cannot be checked')
            return
    else:
        missing = set()
        for name in names:
            code, out = run(['systemctl', '--user', 'is-active', name + '.timer'])
            if code != 0 or out != 'active':  # is-active exits 0 only for an active unit; a nonzero exit is not a pass
                missing.add('%s.timer (%s)' % (name, out[:30] or 'no answer'))
    report('FAIL' if missing else 'PASS', 'timers', 'not running: %s' % ', '.join(sorted(missing)) if missing
           else '%s are loaded' % ', '.join(names))


def check_watcher(ready):
    if not ready:
        report('SKIP', 'watcher', 'not judged: the catalog is not trusted yet, so its watcher to-do would still be open')
        return
    code, out = run(['todo-here', 'list', '--json'], data=True)
    try:
        listing = json.loads(out)
        items = listing['items']
        if not isinstance(items, list):
            raise TypeError('items is not a list')
        if not all(isinstance(i, dict) and isinstance(i.get('id'), str) and i['id'] for i in items):
            raise TypeError('an item has no id')
        ids = [i['id'] for i in items]
        if code != 0:
            raise ValueError('exit %d' % code)
    except (ValueError, KeyError, TypeError, AttributeError):
        report('SKIP', 'watcher', 'todo-here unavailable or not JSON (exit %d): %s' % (code, out[:80]))
        return
    # the watcher's own to-dos (named for delegate-cron) clear when the catalog is trusted; the owner's fleet-sign step is closed by
    # whoever reads this result, so it is a note, not a failure
    open_items = [i for i in ids if re.search(r'delegate-cron', i, re.I)]
    noted = [i for i in ids if re.search(r'fleet-sign', i, re.I)]
    if listing.get('ignored') or listing.get('notes'):
        report('SKIP', 'watcher', 'incomplete todo-here listing, readable items: ' + ', '.join(ids))
        if not open_items:
            return
    report('FAIL' if open_items else 'PASS', 'watcher', 'still open: %s' % ', '.join(open_items) if open_items
           else 'no delegate-cron to-do open' + (' (to close once this passes: %s)' % ', '.join(noted) if noted else ''))


def check_swarm(expect, stage_root):
    """-> (True when the ensure switch is on (the plan's result is ok), False when off, None when the plan could not be read; the number
    of standing agents that plan has)."""
    code, out = run(['env', '-u', 'AGENT_START_DEPTH', 'agent-swarm', 'verify'])  # agent-start refuses a dry run inside a session
    found = re.search(r'digest=([0-9a-f]{64})', out)
    digest = found.group(1) if found else None
    if code != 0 or not digest:
        report('FAIL', 'swarm verify', 'exit %d: %s' % (code, (out.splitlines() or ['no output'])[-1][:150]))
    elif expect != digest:  # the swarm.yml file hash leaves out the prompts the spec names: only the signing digest covers them
        report('FAIL', 'swarm verify', 'the signed digest is %s, the owner was shown %s (the signing digest, not the swarm.yml file hash)' % (digest, expect))
    else:
        report('PASS', 'swarm verify', 'signed digest %s' % digest)
    code, out = run(['agent-swarm', 'status', '--json'], data=True)
    try:
        data = json.loads(out)
    except ValueError:
        data = None
    if code != 0 or not isinstance(data, dict) or not data:
        report('FAIL', 'swarm status', 'no status JSON (exit %d): %s' % (code, out[:150]))
    elif data.get('verified') is True and not data.get('errors') and digest and data.get('applied') == digest:
        report('PASS', 'swarm status', 'verified, serial %s, applied %s' % (data.get('serial'), digest[:12]))
    else:
        report('FAIL', 'swarm status', 'verified=%s applied=%s (verify says %s) signature=%s spec=%s errors=%s' % (
            data.get('verified'), str(data.get('applied'))[:12], str(digest)[:12], data.get('signature'), data.get('spec'),
            str(data.get('errors'))[:80]))
    want, got = tree(stage_root / 'swarm'), tree(HOME / '.config/laptop-setup/swarm')
    bad = sorted(n for n in want if got.get(n) != want[n])  # the installed side also holds the signature and the tool's record
    if 'swarm.yml' not in want:
        report('FAIL', 'swarm files', 'no staged swarm.yml under %s: nothing to compare' % (stage_root / 'swarm'))
    else:
        report('FAIL' if bad else 'PASS', 'swarm files', '%d staged file(s) differ or are missing: %s' % (len(bad), ', '.join(bad[:4]))
               if bad else '%d staged file(s) equal their installed copies' % len(want))
    if not digest:  # nothing signed: a plan without --expect-applied would pass on `no-snapshot`
        report('FAIL', 'swarm ensure --plan', 'not run: there is no signed digest to expect applied')
        return None, 0
    code, out = run(['env', '-u', 'AGENT_START_DEPTH', 'agent-swarm', 'ensure', '--plan', '--expect-applied', digest, '--json'], data=True)
    try:
        plan = json.loads(out)
        result, standing = plan['result'], plan['spec']
        if plan['plan'] is not True or plan['started'] != 0 or not isinstance(plan['agents'], list) or standing != len(plan['agents']):
            raise ValueError
        issues = runpy.run_path(str(Path(__file__).with_name('fleet-agents.py')))['handover'](plan)
    except (KeyError, ValueError, TypeError, AttributeError):
        report('FAIL', 'swarm ensure --plan', 'invalid plan: ' + out[:120])
        return None, 0
    capped = ', '.join(str(row.get('name')) for row in plan['agents']
                       if row.get('starts_left') == 0 and row['state'] != 'blocked')
    detail = f'; starts_left=0: {capped}' if capped else ''
    if issues:
        report('FAIL', 'swarm ensure --plan', 'handover needed: ' + ', '.join(issues) + detail)
    elif result == 'ok' and standing and plan.get('start_possible') is False:
        report('FAIL', 'swarm ensure --plan', 'start_possible is false: check agent-swarm ensure --plan for the reason' + detail)
    elif code == 0 and result in ('ok', 'disabled'):
        report('PASS', 'swarm ensure --plan', f'{result}, {standing} standing (nothing started)')
    else:
        report('FAIL', 'swarm ensure --plan', f'exit {code}, result {result} (needs ok, or disabled while the switch is off){detail}')
    return result == 'ok', standing


def check_burner(ready):
    if sys.platform != 'darwin':
        return
    if not ready:
        report('SKIP', 'burner', 'not judged: the catalog (the filler that replaces the burner) is not trusted yet')
        return
    loaded = launchd_loaded('com.laptop-setup.delegate-lapse-burner')
    if loaded is None:
        report('FAIL', 'burner', 'launchctl cannot be run: the burner job cannot be checked')
    else:
        report('FAIL' if loaded else 'PASS', 'burner', 'the lapse burner job is still loaded' if loaded
               else 'no lapse burner job (the catalog filler replaces it)')


def reexec_for_yaml(argv):
    """`--run` needs PyYAML to read the catalog (see has_prefetch); the system python3 has none, the checkout's venv does: run again
    under it, once."""
    try:
        import yaml  # noqa: F401
        return
    except ImportError:
        pass
    venv = REPO / '.venv/bin/python3'
    if os.environ.get('ACCEPT_POST_SIGN_REEXEC') or not venv.is_file():
        return
    os.environ['ACCEPT_POST_SIGN_REEXEC'] = '1'
    try:
        os.execv(str(venv), [str(venv), '-I', str(Path(__file__).resolve())] + list(argv[1:]))
    except OSError:  # not executable: carry on, and --run refuses with its own message
        pass


def has_prefetch(text, task):
    """True when the task carries a `prefetch` key (its run starts one job per new item, not one folder), or when the catalog cannot
    be parsed to show it does not: YAML has too many spellings of a key (escapes, anchors) for a text scan, so no PyYAML refuses."""
    try:
        import yaml
        return any(isinstance(t, dict) and t.get('id') == task and 'prefetch' in t for t in yaml.safe_load(text).get('tasks') or [])
    except Exception:
        return True


def check_run(task, ids, wait_s, text):
    if ids is not None and task not in ids:
        report('FAIL', 'run ' + task, 'not a task of the catalog (%s)' % ', '.join(ids))
        return
    if has_prefetch(text, task):
        report('FAIL', 'run ' + task, 'not started: a prefetch task starts a job per new item and prints no run folder (or the catalog cannot be '
               'parsed, which needs PyYAML (run under .venv/bin/python3), to show it is not one); run it by hand')
        return
    code, out = run(['delegate-cron', 'run', task], data=True)
    lines = out.splitlines()
    rundir = lines[-1].split(': ', 1)[1].strip() if lines and lines[-1].startswith('started: ') else ''
    if code or not rundir.startswith('/') or '/delegate/runs/' not in rundir:
        report('FAIL', 'run ' + task, 'exit %d, no run folder was confirmed: %s' % (code, out[:200]))
        return
    deadline, outcome = time.time() + wait_s, None
    while time.time() < deadline:  # the timer's tick harvests the run: status is only read here
        code, out = run(['delegate-cron', 'status', '--json'], data=True)
        try:
            last = json.loads(out)['tasks'][task].get('last') or {}
            last = last if isinstance(last, dict) else {}
        except (ValueError, KeyError, TypeError, AttributeError):
            last = {}
        if code == 0 and last.get('run') == rundir and isinstance(last.get('outcome'), str) and last['outcome'] != 'started':
            outcome = last['outcome']
            break
        time.sleep(15)
    report('PASS' if outcome == 'ok' else 'FAIL', 'run ' + task, 'outcome %s (%s)' % (outcome or 'not harvested in %d s (or a scheduled '
           'run of the same task replaced its record: read the results folder)' % wait_s, rundir))


def main():
    p = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    p.add_argument('--expect-catalog', required=True, help='the catalog sha256 `make fleet-sign` showed')
    p.add_argument('--expect-swarm', required=True, help='the swarm signing digest `make fleet-sign` showed (the `digest` line; not the swarm.yml file hash)')
    p.add_argument('--run', metavar='TASK', help='also start one real run of this catalog task (spends quota), only if all else passed')
    p.add_argument('--run-wait', type=int, default=1200, help='seconds to wait for that run')
    args = p.parse_args()
    if args.run:
        reexec_for_yaml(sys.argv)
    for value in (args.expect_catalog, args.expect_swarm):
        if not HEX64.match(value):
            p.error('a full lowercase sha256 (64 hex digits) is expected, as fleet-sign printed it: %s' % value)
    cat_dir, stage_root = HOME / '.config/laptop-setup/delegate-cron', HOME / '.local/state/fleet-staging'
    have, ids = check_catalog(cat_dir, stage_root / 'delegate-cron', args.expect_catalog)
    ready = check_trust(cat_dir, have, ids)
    check_delegate_cron(ready)
    check_plan(ids, ready, have)
    ensure_on, standing = check_swarm(args.expect_swarm, stage_root)
    check_timers(bool(ensure_on))
    check_watcher(ready)
    check_burner(ready)
    if args.run:
        if any(r != 'PASS' for r in RESULTS):
            report('FAIL', 'run ' + args.run, 'not started: an earlier check failed or was skipped')
        else:
            try:
                text = (cat_dir / 'catalog.yml').read_text(errors='replace')
            except OSError:
                text = None
            if text is None:
                report('FAIL', 'run ' + args.run, 'not started: the catalog cannot be read to tell whether the task prefetches')
            else:
                check_run(args.run, ids, args.run_wait, text)
    code = 1 if 'FAIL' in RESULTS else 3 if 'SKIP' in RESULTS else 0
    print('\n%d PASS, %d FAIL, %d SKIP' % tuple(RESULTS.count(n) for n in ('PASS', 'FAIL', 'SKIP')))
    if code == 1:
        print('next: fix the first FAIL above (an unsigned machine needs `make fleet-sign` from its owner), '
              'then run this script again')
    elif code == 3:
        print('next: nothing failed but a check was skipped (see SKIP above): make it runnable (for watcher, `todo-here list --json`) and '
              'run this script again')
    elif code == 0:
        print('next: close the owner\'s to-do once you have checked it (`todo-here done fleet-sign-<machine>`); this script clears nothing%s'
              % ('' if args.run else '. Add `--run TASK` for one real run (spends quota)'))
        if ensure_on is False and standing:  # nothing else says so: the plan above passes with the switch off, and then no standing agent ever starts
            print('then: the standing agents are not switched on yet: `make fleet-ensure-on`, once the hand-started sessions that do their '
                  'work have ended (docs/delegate-cron.md, "Setting it up")')
    return code


if __name__ == '__main__':
    sys.exit(main())
