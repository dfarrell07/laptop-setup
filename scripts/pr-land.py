#!/usr/bin/env python3
"""pr-land: wait for a pull request's checks, rerun the known flaky ones, merge the reviewed head, print the merge sha.

    scripts/pr-land.py 407 --reviewed-head SHA --base main  # pin the base seen at review
    scripts/pr-land.py 113 --reviewed-head SHA --base main --repo OWNER/NAME   # another repo
    scripts/pr-land.py 407 --no-merge          # wait for green checks without merging

Exit codes: 0 merged (or only waited, with --no-merge), 1 checks failed, review no longer matches, or merge refused,
2 the PR conflicts with its base, 3 timed out or requirements unreadable, 4 the PR was closed unmerged.
The last line on success is `MERGED <repo>#<number> <sha>`: the sha to hand to whoever applies the change elsewhere.
Only `gh` is needed. Failed checks whose name matches --rerun-re (default: the network-bound jobs that flake) are rerun
with `gh run rerun --failed`, at most --reruns times per head commit. Required checks and aggregate jobs must report
success. Required checks that have yet to register count as pending. Merging requires both --reviewed-head and --base.
The base must match before each merge attempt and on confirmation. GitHub only pins the head atomically:
a retarget in between can be reported after the merge but cannot be prevented or undone here.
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
AGGREGATES = {'All Checks Pass', 'All Molecule Checks Pass'}
DEFAULT_RERUN_RE = r'Repository Guards|Molecule|Galaxy|Check Markdown Links'


def gh(args, repo=None, check=True):
    cmd = ['gh', *args] + (['--repo', repo] if repo else [])
    done = subprocess.run(cmd, capture_output=True, text=True)
    if check and done.returncode:
        raise RuntimeError(f'{" ".join(cmd)}: {(done.stderr or done.stdout).strip()}')
    return done


def view(number, repo, *, snapshot=False):
    fields = 'state,headRefOid,headRefName,headRepository,isCrossRepository,baseRefName,mergeCommit'
    if snapshot:
        fields += ',mergeable,statusCheckRollup,mergeStateStatus'
    # the API drops now and then: three tries before giving up
    for attempt in range(3):
        done = gh(['pr', 'view', str(number), '--json', fields], repo, check=False)
        if done.returncode == 0:
            return json.loads(done.stdout)
        time.sleep(2 * attempt + 1)
    raise RuntimeError(f'gh pr view {number}: {(done.stderr or done.stdout).strip()}')


def check_base(data, expected, number):
    base = data.get('baseRefName')
    if not base:
        raise RuntimeError(f'cannot read the base branch of #{number}')
    if expected is not None and base != expected:
        raise RuntimeError(f'#{number} targets {base}, expected {expected}: review the new base before merging')
    return base


def relevant(run, number, base, source):
    branch, cross_repo, head_id = source
    if not branch or run.get('head_branch') != branch:
        return False
    repo_id = (run.get('repository') or {}).get('id')
    head_repo = run.get('head_repository') or {}
    if cross_repo:
        # gh pr view returns the GraphQL node ID, not the numeric REST ID.
        if not head_id or head_repo.get('node_id') != head_id:
            return False
    elif not repo_id or head_repo.get('id') != repo_id:
        return False
    if run['event'] == 'push':
        return not cross_repo
    if run['event'] != 'pull_request':
        return False
    prs = run.get('pull_requests')
    for pr in prs or []:
        target = pr.get('base') or {}
        if (pr.get('number') == number and target.get('ref') == base
                and repo_id and (target.get('repo') or {}).get('id') == repo_id):
            return True
    return not prs


def latest_runs(repo, head, number, base, source):
    """Map runs to the latest candidate per workflow and event. Keep ignored IDs distinct from unknown ones."""
    path = 'repos/{owner}/{repo}' if not repo else f'repos/{repo}'
    done = gh(['api', f'{path}/actions/runs?head_sha={head}&per_page=100', '--paginate', '--slurp'])
    runs = (run for page in json.loads(done.stdout) for run in page['workflow_runs'])
    newest, out, unlinked = {}, {}, set()
    for run in sorted(runs, key=lambda run: -run['id']):
        run_id = str(run['id'])
        if run['head_sha'] != head or not relevant(run, number, base, source):
            out[run_id] = None
            continue
        if run['event'] == 'pull_request' and not run.get('pull_requests'):
            # An unlinked run can keep its workflow pending, but can never replace a linked run.
            unlinked.add(run_id)
            out[run_id] = run if run['status'] != 'completed' else None
            continue
        out[run_id] = newest.setdefault((run['workflow_id'], run['event']), run)
    return out, unlinked


def rollup_jobs(items):
    jobs = []
    for item in items:
        match = re.search(r'/actions/runs/(\d+)', item.get('detailsUrl') or '')
        jobs.append((item.get('name') or item.get('context'), match.group(1) if match else None, item))
    return jobs


def checks(jobs, latest, unlinked, needed, allow_no_checks):
    # Either event may still report a required job, regardless of run ID.
    unfinished = {run['workflow_id'] for run in latest.values() if run and run['status'] != 'completed'}
    seen = {(name, run) for name, run, _ in jobs}
    needed = needed | {name for name, _ in seen if name in AGGREGATES}
    missing = needed.copy()
    reported = False
    pending, bad = [], []
    for name, run, item in jobs:
        current = latest.get(run)
        strict = name in needed
        result = item.get('conclusion') if 'status' in item else item['state']
        latest_id = str(current['id']) if current else run
        if (run in unlinked or (strict and current and current['workflow_id'] in unfinished)
                or (latest_id != run and current['status'] != 'completed')):
            pending.append((name, latest_id))
            continue
        if latest_id != run:
            if (name, latest_id) in seen:
                continue
            if strict:  # the replacement ended without reporting this job
                bad.append((name, None))
            elif result in BAD and current.get('conclusion') != 'success':
                bad.append((name, run))
            continue
        if result == 'SUCCESS' and run and not current:
            continue  # Success needs a confirmed link to this PR or its branch.
        reported = True
        missing.discard(name)
        if item.get('status', 'COMPLETED') != 'COMPLETED' or result in ('PENDING', 'EXPECTED'):
            pending.append((name, run))
        elif result in BAD or (strict and result != 'SUCCESS'):
            bad.append((name, run))
    pending.extend((name, None) for name in missing)
    if not reported and not pending and not bad and not allow_no_checks:
        pending.append(('(no checks reported yet)', None))
    return pending, bad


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
    """Names that need literal SUCCESS. GitHub enforces producer pins at the final merge gate."""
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


def check_merged(data, base, head, number):
    actual_base, actual_head = data.get('baseRefName'), data.get('headRefOid')
    if not actual_base or (base and actual_base != base) or (head and actual_head != head):
        raise RuntimeError(f'#{number} already merged into {actual_base} at head {actual_head}, '
                           f'expected {base or actual_base} at {head or actual_head}. This helper cannot undo the merge.')


def land(args, say=functools.partial(print, flush=True), sleep=time.sleep, clock=time.monotonic):
    repo, number = args.repo, args.number
    base = args.base
    deadline = clock() + args.timeout
    reruns = {}
    awaiting_reset, stale, policy_waits = False, 0, 0
    lookups = 0
    shown, cancelled = None, set()
    refreshed = False
    head = source = None
    while True:
        if head is None:
            data = view(number, repo)
        else:
            needed = required(repo, base)
            latest, unlinked = latest_runs(repo, head, number, base, source)
            # Read the rollup after Actions so a completed replacement has a chance to appear.
            data = view(number, repo, snapshot=True)
        if data['state'] == 'CLOSED':
            say(f'#{number} was closed without a merge')
            return 4
        if data['state'] == 'MERGED':
            check_merged(data, base, args.reviewed_head, number)
            return finish(data, repo, number, say)
        base = check_base(data, base, number)
        if args.reviewed_head and data['headRefOid'] != args.reviewed_head:
            say(f'#{number} changed since review: review {data["headRefOid"]} before merging')
            return 1
        head_source = (data['headRefName'], data['isCrossRepository'], (data.get('headRepository') or {}).get('id'))
        if data['headRefOid'] != head or head_source != source:
            source = head_source
            head = data['headRefOid']  # first look or a push while watching with --no-merge
            continue
        if data.get('mergeable') == 'CONFLICTING':
            say(f'#{number} conflicts with its base: rebase it first')
            return 2
        lookups = lookups + 1 if needed is None else 0
        if lookups >= 3:
            say('cannot read the required checks of the base branch: retry later')
            return 3
        ignored = {run for run, current in latest.items() if current is None}
        all_jobs = rollup_jobs(data.get('statusCheckRollup') or [])
        rollup = [job for job in all_jobs if job[1] not in ignored]
        unknown = {run for _, run, _ in rollup if run and run not in latest}
        if unknown and not refreshed:
            # A replacement may have started between the Actions and PR reads. Refresh both once before polling.
            refreshed = True
            continue
        refreshed = False
        waiting_jobs, bad = checks(rollup, latest, unlinked, needed or set(), args.allow_no_checks)
        pending = list(dict.fromkeys(name for name, _ in waiting_jobs))
        if unknown:
            pending.append('Actions run metadata for ' + ', '.join(sorted(unknown)))
        if data.get('mergeable') == 'UNKNOWN':
            pending.append('(mergeability still computed)')
        if needed is None:
            pending.append('(required checks not read yet)')
        if pending:
            awaiting_reset = False  # a rerun shows up as pending: the stale failure is gone
        # While jobs are pending, their aggregate can still show an old failure.
        jobs = {run for name, run in bad if run and name not in AGGREGATES} | {run for _, run in waiting_jobs if run}
        bad = [(name, run) for name, run in bad if name not in AGGREGATES or run not in jobs]
        flaky = all(name not in AGGREGATES and re.search(args.rerun_re, name) and run for name, run in bad)
        if bad and not flaky:  # a hard failure does not wait for the rest
            say(f'failed: {", ".join(name for name, _ in bad)} (not a flaky job: fix it)')
            return 1
        if not pending and not bad and not args.no_merge:
            verdict = data.get('mergeStateStatus')
            if verdict == 'UNKNOWN':
                pending.append('GitHub merge state UNKNOWN')
            elif verdict not in ('CLEAN', 'HAS_HOOKS', 'UNSTABLE'):
                say(f'#{number}: GitHub merge state {verdict}, refusing to merge')
                return 2 if verdict == 'DIRTY' else 1
        if pending:
            held = {name for name, _, item in rollup if item.get('status') not in (None, 'IN_PROGRESS', 'COMPLETED')}
            waiting = ', '.join(f'{name} (queued)' if name in held else name
                                for name in ([n for n in pending if n not in AGGREGATES] or pending))
            for name, run, item in all_jobs:
                if run in unlinked and (name, None) in waiting_jobs and item.get('conclusion') == 'SUCCESS':
                    waiting += f' ({name} ignored because run {run} lists no pull request)'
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
            if awaiting_reset and stale < 5:  # right after a rerun the old failure can still be shown
                stale += 1
                sleep(args.poll)
                continue
            if reruns.get(head, 0) >= args.reruns:
                say(f'failed after {args.reruns} reruns: {", ".join(name for name, _ in bad)}')
                return 1
            reruns[head] = reruns.get(head, 0) + 1
            awaiting_reset, stale = True, 0
            for run in sorted({run for _, run in bad}):
                say(f'rerunning the failed jobs of run {run} (try {reruns[head]} of {args.reruns})')
                done = gh(['run', 'rerun', run, '--failed'], repo, check=False)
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
            if data['state'] == 'MERGED':
                check_merged(data, base, args.reviewed_head, number)
                if (data.get('mergeCommit') or {}).get('oid'):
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
    parser.add_argument('--base', help='base branch seen at review (required to merge)')
    parser.add_argument('--no-merge', action='store_true', help='only wait for green checks')
    parser.add_argument('--allow-no-checks', action='store_true', help='allow an empty rollup when no checks are required')
    parser.add_argument('--timeout', type=float, default=3600, help='seconds to wait for checks (default 3600)')
    parser.add_argument('--poll', type=float, default=20, help='seconds between looks (default 20)')
    parser.add_argument('--reruns', type=int, default=2, help='reruns of flaky failed jobs per head commit (default 2)')
    parser.add_argument('--rerun-re', default=DEFAULT_RERUN_RE, help='names of jobs worth a rerun when they fail')
    parser.add_argument('--method', choices=('rebase', 'squash'), default='rebase')
    parser.add_argument('--reviewed-head', help='full commit SHA reviewed (required to merge)')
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
