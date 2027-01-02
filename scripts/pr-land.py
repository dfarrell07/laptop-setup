#!/usr/bin/env python3
"""pr-land: wait for a pull request's checks, rerun the known flaky ones, merge the reviewed head, print the merge sha.

    scripts/pr-land.py 407 --reviewed-head SHA --base main  # the repo of the current directory
    scripts/pr-land.py 113 --reviewed-head SHA --base main --repo OWNER/NAME   # another repo
    scripts/pr-land.py 407 --no-merge          # only wait: exit 0 when every check passed

Exit codes: 0 merged (or only waited, with --no-merge), 1 a check failed that a rerun does not fix (or reruns ran out),
2 the PR conflicts with its base, 3 timed out or requirements unreadable, 4 the PR was closed unmerged.
The last line on success is `MERGED <repo>#<number> <sha>`: the sha to hand to whoever applies the change elsewhere.
Only `gh` is needed. Failed checks whose name matches --rerun-re (default: the network-bound jobs that flake) are rerun
with `gh run rerun --failed`, at most --reruns times per head commit; aggregate jobs can be rerun with their failing jobs
but must pass. Checks the base branch's protection requires count as pending until
they show up: right after a push only some workflows have registered, and a merge then would be refused.
What it waits for is printed when it changes, a job no runner has started marked (queued); a queued job is only waited
for. While one is queued, runs of this PR that a newer run for its current head replaced are cancelled (not with
--no-merge)."""
import argparse
import functools
import json
import re
import subprocess
import sys
import time
from urllib.parse import quote

BAD = {'FAILURE', 'TIMED_OUT', 'CANCELLED', 'ACTION_REQUIRED', 'STARTUP_FAILURE', 'ERROR'}
AGGREGATE = re.compile(r'^All (?:Molecule )?Checks Pass$')
DEFAULT_RERUN_RE = r'Repository Guards|Molecule|Galaxy|Check Markdown Links'


def gh(args, repo=None, check=True):
    cmd = ['gh', *args] + (['--repo', repo] if repo else [])
    done = subprocess.run(cmd, capture_output=True, text=True)
    if check and done.returncode:
        raise RuntimeError(f'{" ".join(cmd)}: {(done.stderr or done.stdout).strip()}')
    return done


def view(number, repo):
    fields = 'state,mergeable,mergeStateStatus,headRefOid,baseRefName,statusCheckRollup,mergeCommit'
    # the API drops now and then: three tries before giving up
    for attempt in range(3):
        done = gh(['pr', 'view', str(number), '--json', fields], repo, check=False)
        if done.returncode == 0:
            return json.loads(done.stdout)
        time.sleep(2 * attempt + 1)
    raise RuntimeError(f'gh pr view {number}: {(done.stderr or done.stdout).strip()}')


def replaced(repo, head, number):
    """The newest run of the same workflow and event for each older run on HEAD, by the older run's id. A PR closed and
    reopened has several runs on one commit, and GitHub keeps the checks of all of them. A run for another event replaces
    nothing: a manually started run skips the steps that only a pull request's run has."""
    path = 'repos/{owner}/{repo}' if not repo else f'repos/{repo}'
    done = gh(['api', f'{path}/actions/runs?head_sha={head}&per_page=100'], check=False)
    newest, out = {}, {}
    for run in sorted(json.loads(done.stdout)['workflow_runs'] if done.returncode == 0 else [], key=lambda run: -run['id']):
        prs = run.get('pull_requests') or []
        repo_id = (run.get('repository') or {}).get('id')
        if len(prs) != 1 or not repo_id or prs[0].get('number') != number or (
                ((prs[0].get('base') or {}).get('repo') or {}).get('id') != repo_id):
            continue  # no unambiguous link to this PR
        newer = newest.setdefault((repo_id, run['workflow_id'], run['event']), run)
        if newer is not run:
            out[str(run['id'])] = newer
    return out


def checks(data, repo, number, needed, retarget):
    """(name, pending, bad, run id or None) for each check of a PR: check runs and commit statuses alike. A bad check of a
    replaced run is pending until the newer run is over, and then gone when that run succeeded: its own checks say how it
    went. A newer run that failed or was cancelled leaves the bad check standing, as its jobs may never reach the rollup;
    RETARGET then maps the check's run to the newer one, which is what a rerun has to run."""
    out = []
    for item in data.get('statusCheckRollup') or []:
        name = item.get('name') or item.get('context') or '?'
        if 'status' in item:  # a check run
            pending = item['status'] != 'COMPLETED'
            bad = item.get('conclusion') in BAD
        else:  # a commit status
            pending = item.get('state') in ('PENDING', 'EXPECTED')
            bad = item.get('state') in BAD
        if AGGREGATE.search(name):
            needed.add(name)
        if not pending and name in needed and item.get('conclusion', item.get('state')) != 'SUCCESS':
            bad = True
        match = re.search(r'/actions/runs/(\d+)', item.get('detailsUrl') or item.get('targetUrl') or '')
        out.append((name, pending, bad, match.group(1) if match else None))
    newer = replaced(repo, data['headRefOid'], number) if any(bad for _, _, bad, _ in out) else {}
    seen = {(name, run) for name, _, _, run in out}
    settled = []
    for name, pending, bad, run in out:
        if not (bad and run in newer):
            settled.append((name, pending, bad, run))
        elif newer[run]['status'] != 'completed':
            settled.append((name, True, False, run))
        elif (name, str(newer[run]['id'])) in seen:
            continue  # the newer run reports this very job: its own check says how it went
        elif newer[run].get('conclusion') != 'success':  # it ended badly and its jobs may never show: the failure stands
            retarget[run] = str(newer[run]['id'])
            settled.append((name, pending, bad, run))
    return settled


def queued(data):
    """Names of the check runs no runner has started yet."""
    return {item.get('name') for item in data.get('statusCheckRollup') or []
            if item.get('status') not in (None, 'IN_PROGRESS', 'COMPLETED')}


def cancel_superseded(repo, number, say, cancelled):
    """Cancel this PR's unfinished runs that a newer run of the same workflow for its current head replaced. The head is
    read after the runs are listed and only older runs go, so a push made meanwhile loses nothing."""
    path = 'repos/{owner}/{repo}' if not repo else f'repos/{repo}'
    done = gh(['api', f'{path}/actions/runs?event=pull_request&per_page=100'], check=False)
    if done.returncode:
        return
    # GitHub can list PRs of other repositories on a run, so the number alone does not name this PR
    mine = [run for run in json.loads(done.stdout).get('workflow_runs', [])
            if any(other.get('number') == number and other['base']['repo']['id'] == run['repository']['id']
                   for other in run.get('pull_requests') or [])]
    waiting = [run for run in mine if run['status'] != 'completed' and run['id'] not in cancelled]
    if not waiting:
        return
    done = gh(['pr', 'view', str(number), '--json', 'headRefOid'], repo, check=False)
    if done.returncode:
        return
    head = json.loads(done.stdout)['headRefOid']
    newest = {}
    for run in mine:
        if run['head_sha'] == head:
            newest[run['workflow_id']] = max(run['id'], newest.get(run['workflow_id'], 0))
    for run in waiting:
        if run['head_sha'] != head and run['id'] < newest.get(run['workflow_id'], 0):
            cancelled.add(run['id'])
            say(f'cancelling run {run["id"]}: superseded on this PR')
            gh(['run', 'cancel', str(run['id'])], repo, check=False)


def required(repo, base):
    """Required names from classic protection and rulesets, or None to retry."""
    path = 'repos/{owner}/{repo}' if not repo else f'repos/{repo}'
    branch = quote(base, safe='')
    done = gh(['api', f'{path}/branches/{branch}/protection/required_status_checks', '--jq', '.contexts[]'], check=False)
    if done.returncode and not ('HTTP 404' in done.stderr and ('Branch not protected' in done.stderr or
                                                              'Required status checks not enabled' in done.stderr)):
        return None
    needed = set(done.stdout.splitlines()) if not done.returncode else set()
    done = gh(['api', f'{path}/rules/branches/{branch}', '--paginate', '--slurp'], check=False)
    if done.returncode:
        return None
    for page in json.loads(done.stdout):
        for rule in page:
            if rule['type'] == 'required_status_checks':
                needed.update(item['context'] for item in rule['parameters']['required_status_checks'])
    return needed


def land(args, say=functools.partial(print, flush=True), sleep=time.sleep, clock=time.monotonic):
    repo, number = args.repo, args.number
    deadline = clock() + args.timeout
    reruns = {}
    awaiting_reset, stale, policy_waits = False, 0, 0
    lookups = 0
    shown, cancelled = None, set()
    while True:
        data = view(number, repo)
        if data['state'] == 'CLOSED':
            say(f'#{number} was closed without a merge')
            return 4
        base = data.get('baseRefName')
        if not base or (args.base and base != args.base):
            raise RuntimeError(f'#{number} targets {base}, expected {args.base}: review the base before merging')
        if args.reviewed_head and data['headRefOid'] != args.reviewed_head:  # merged by someone else or not
            say(f'#{number} changed since review: review {data["headRefOid"]} before merging')
            return 1
        if data['state'] == 'MERGED':
            return finish(data, repo, number, say)
        if data.get('mergeable') == 'CONFLICTING':
            say(f'#{number} conflicts with its base: rebase it first')
            return 2
        needed = required(repo, base)
        lookups = lookups + 1 if needed is None else 0
        if lookups >= 3:
            say('cannot read the required checks of the base branch: retry later')
            return 3
        if not isinstance(data.get('statusCheckRollup'), list):
            raise RuntimeError(f'cannot read checks for #{number}')
        retarget = {}
        rolled = checks(data, repo, number, needed if needed is not None else set(), retarget)
        pending = [name for name, wait, _, _ in rolled if wait]
        if not rolled and not (args.allow_no_checks and not data['statusCheckRollup']):
            pending = ['(no checks reported yet)']
        elif data.get('mergeable') == 'UNKNOWN':
            pending = ['(mergeability still computed)']
        # right after a push only some workflows have registered: a required check not shown yet is still to come
        if needed is None:
            pending.append('(required checks not read yet)')
        else:
            pending += sorted(needed - {name for name, _, _, _ in rolled})
        if pending:
            awaiting_reset = False  # a rerun shows up as pending: the stale failure is gone
        bad = [(name, run) for name, _, failed, run in rolled if failed]
        # A failed aggregate is rerun with its failing jobs, never treated as green on its own.
        # nor is it judged while jobs of its run are still going (a rerun shows the old aggregate failure meanwhile)
        jobs = {run for name, run in bad if not AGGREGATE.search(name)} | {run for _, wait, _, run in rolled if wait and run}
        bad = [(name, run) for name, run in bad if not AGGREGATE.search(name) or run not in jobs]
        flaky = all(not AGGREGATE.search(name) and re.search(args.rerun_re, name) and run for name, run in bad)
        if bad and not flaky:  # a hard failure does not wait for the rest
            say(f'failed: {", ".join(name for name, _ in bad)} (not a flaky job: fix it)')
            return 1
        # Leave manual or unrelated runs on the same SHA and reruns finishing between reads to GitHub's verdict.
        if not pending and not bad and not args.no_merge:
            verdict = data.get('mergeStateStatus')
            if verdict == 'UNKNOWN':
                pending.append('GitHub merge state UNKNOWN')
            elif verdict not in ('CLEAN', 'HAS_HOOKS', 'UNSTABLE'):
                say(f'#{number}: GitHub merge state {verdict}, refusing to merge')
                return 2 if verdict == 'DIRTY' else 1
        if pending:
            held = queued(data)
            waiting = ', '.join(f'{name} (queued)' if name in held else name
                                for name in ([n for n in pending if not AGGREGATE.search(n)] or pending))
            if clock() >= deadline:
                say(f'timed out waiting for: {waiting}')
                return 3
            if waiting != shown:
                say(f'waiting for: {waiting}')
                shown = waiting
            if held and not args.no_merge:
                cancel_superseded(repo, number, say, cancelled)
            sleep(args.poll)
            continue
        if bad:
            head = data['headRefOid']
            if awaiting_reset and stale < 5:  # right after a rerun the old failure can still be shown
                stale += 1
                sleep(args.poll)
                continue
            if reruns.get(head, 0) >= args.reruns:
                say(f'failed after {args.reruns} reruns: {", ".join(name for name, _ in bad)}')
                return 1
            reruns[head] = reruns.get(head, 0) + 1
            awaiting_reset, stale = True, 0
            for run in sorted({retarget.get(run, run) for _, run in bad}):
                # the whole of a newer run: it may have ended before the job to rerun ever started
                whole = run in retarget.values()
                say(f'rerunning {"run" if whole else "the failed jobs of run"} {run} (try {reruns[head]} of {args.reruns})')
                done = gh(['run', 'rerun', run] + ([] if whole else ['--failed']), repo, check=False)
                if done.returncode:  # e.g. the run is already running again: keep watching
                    say(f'rerun not accepted: {(done.stderr or done.stdout).strip()}')
            sleep(args.poll)
            continue
        if args.no_merge:
            say(f'#{number}: all checks passed')
            return 0
        # --match-head-commit: a push after the last look is not merged untested
        done = gh(['pr', 'merge', str(number), '--' + args.method, '--match-head-commit', args.reviewed_head], repo, check=False)
        if done.returncode:
            say(f'merge refused: {(done.stderr or done.stdout).strip()}')
            # a required check that has not reported yet (right after a push) is refused by policy: wait, a few times
            if 'base branch policy' in (done.stderr or done.stdout) and policy_waits < 10 and clock() < deadline:
                policy_waits += 1
                sleep(args.poll)
                continue
            return 1
        for _ in range(10):  # the merge commit shows up a moment later
            data = view(number, repo)
            if data['state'] == 'CLOSED':
                say(f'#{number} was closed without a merge')
                return 4
            if data['state'] == 'MERGED' and (data.get('baseRefName') != args.base or data.get('headRefOid') != args.reviewed_head):
                say(f'#{number} already merged into {data.get("baseRefName")} at head {data.get("headRefOid")}, '
                    f'expected {args.base} at {args.reviewed_head}')
                return 1
            if data['state'] == 'MERGED' and (data.get('mergeCommit') or {}).get('oid'):
                return finish(data, repo, number, say)
            sleep(min(args.poll, 3))
        if data['state'] == 'MERGED':
            return finish(data, repo, number, say)
        say(f'timed out confirming the merge of #{number}')
        return 3


def finish(data, repo, number, say):
    sha = (data.get('mergeCommit') or {}).get('oid') or 'unknown'
    say(f'MERGED {repo or "this repo"}#{number} {sha}')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('number', type=int)
    parser.add_argument('--repo', help='OWNER/NAME (default: the repo of the current directory)')
    parser.add_argument('--no-merge', action='store_true', help='only wait for green checks')
    parser.add_argument('--base', help='base branch seen at review (required to merge)')
    parser.add_argument('--allow-no-checks', action='store_true', help='allow an empty rollup when no checks are required')
    parser.add_argument('--timeout', type=float, default=3600, help='seconds to wait for checks (default 3600)')
    parser.add_argument('--poll', type=float, default=20, help='seconds between looks (default 20)')
    parser.add_argument('--reruns', type=int, default=2, help='reruns of flaky failed jobs per head commit (default 2)')
    parser.add_argument('--rerun-re', default=DEFAULT_RERUN_RE, help='names of jobs worth a rerun when they fail')
    parser.add_argument('--method', choices=('rebase', 'squash'), default='rebase')
    parser.add_argument('--reviewed-head', help='full commit SHA reviewed for merge')
    args = parser.parse_args(argv)
    if not args.no_merge and not args.reviewed_head:
        parser.error('--reviewed-head SHA is required to merge')
    if not args.no_merge and not args.base:
        parser.error('--base BRANCH is required to merge')
    try:
        return land(args)
    except (RuntimeError, OSError, ValueError) as error:
        print(f'pr-land: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
