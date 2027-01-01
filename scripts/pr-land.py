#!/usr/bin/env python3
"""pr-land: wait for a pull request's checks, rerun the known flaky ones, merge the reviewed head, print the merge sha.

    scripts/pr-land.py 407 --reviewed-head SHA --base main  # pin the base seen at review
    scripts/pr-land.py 113 --reviewed-head SHA --repo OWNER/NAME   # another repo
    scripts/pr-land.py 407 --no-merge          # wait for green checks without merging

Exit codes: 0 merged (or only waited, with --no-merge), 1 checks failed, review no longer matches, or merge refused,
2 the PR conflicts with its base, 3 timed out or requirements unreadable, 4 the PR was closed unmerged.
The last line on success is `MERGED <repo>#<number> <sha>`: the sha to hand to whoever applies the change elsewhere.
Only `gh` is needed. Failed checks whose name matches --rerun-re (default: the network-bound jobs that flake) are rerun
with `gh run rerun --failed`, at most --reruns times per head commit. Required checks and aggregate jobs must report
success. Required checks that have yet to register count as pending. The base must still match the first view of the PR
(or --base, when supplied) before each merge attempt and on confirmation. GitHub only pins the head atomically:
a retarget in between can be reported after the merge but cannot be prevented or undone here.
What it waits for is printed when it changes, a job no runner has started marked (queued); a queued job is only waited
for. While one is queued, runs of this PR that a newer run for its current head replaced are cancelled (not with
--no-merge)."""
import argparse
from collections import namedtuple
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


def view(number, repo, fields='state,mergeable,headRefOid,baseRefName,mergeCommit'):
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


# gh pr view omits the producer and workflow identity. Read both on the exact head we inspected.
ROLLUP = """
query($owner: String!, $repo: String!, $head: GitObjectID!, $endCursor: String) {
  repository(owner: $owner, name: $repo) {
    object(oid: $head) {
      ... on Commit {
        statusCheckRollup {
          contexts(first: 100, after: $endCursor) {
            pageInfo { hasNextPage endCursor }
            nodes {
              ... on CheckRun { name status conclusion checkSuite { app { databaseId } workflowRun { url } } }
              ... on StatusContext { context state }
            }
          }
        }
      }
    }
  }
}
"""


def rollup(repo, head):
    owner, name = (repo or '{owner}/{repo}').split('/')
    field = '-f' if repo else '-F'  # gh expands repository placeholders in typed fields
    done = gh(['api', 'graphql', '--paginate', '--slurp', '-f', 'query=' + ROLLUP,
               field, 'owner=' + owner, field, 'repo=' + name, '-f', 'head=' + head])
    items = []
    for page in json.loads(done.stdout):
        result = page['data']['repository']['object']['statusCheckRollup']
        if result is not None:
            items.extend(result['contexts']['nodes'])
    return items


def replaced(repo, head, number):
    """The newest run of the same workflow and event for each older run on HEAD, by the older run's id. A PR closed and
    reopened has several runs on one commit, and GitHub keeps the checks of all of them. A run for another event replaces
    nothing: a manually started run skips the steps that only a pull request's run has."""
    path = 'repos/{owner}/{repo}' if not repo else f'repos/{repo}'
    done = gh(['api', f'{path}/actions/runs?head_sha={head}&per_page=100', '--paginate', '--slurp'])
    runs = (run for page in json.loads(done.stdout) for run in page['workflow_runs'])
    newest, out = {}, {}
    for run in sorted(runs, key=lambda run: -run['id']):
        prs = run.get('pull_requests') or []
        repo_id = (run.get('repository') or {}).get('id')
        if len(prs) != 1 or not repo_id or prs[0].get('number') != number or (
                ((prs[0].get('base') or {}).get('repo') or {}).get('id') != repo_id):
            continue  # no unambiguous link to this PR
        newer = newest.setdefault((repo_id, run['workflow_id'], run['event']), run)
        if newer is not run:
            out[str(run['id'])] = newer
    return out


Check = namedtuple('Check', 'name app run pending result')


def check(item):
    if 'context' in item:
        return Check(item['context'], None, None, item['state'] in ('PENDING', 'EXPECTED'), item['state'])
    suite = item['checkSuite']
    app = (suite['app'] or {}).get('databaseId')
    # Only GitHub's workflow association identifies an Actions job. A status can link anywhere.
    workflow = suite['workflowRun']
    run = re.search(r'/actions/runs/(\d+)', workflow['url']) if workflow else None
    if workflow and not run:
        raise RuntimeError(f"cannot identify the Actions run for {item['name']}")
    return Check(item['name'], app, run.group(1) if run else None, item['status'] != 'COMPLETED', item.get('conclusion'))


def checks(items, repo, head, number, needed):
    """Evaluate the current jobs, keeping each required producer distinct."""
    jobs = [check(item) for item in items]
    newer = replaced(repo, head, number) if any(job.run for job in jobs) else {}
    seen = {(job.name, job.app, job.run) for job in jobs}
    missing = needed.copy()
    pending, bad = [], []
    for job in jobs:
        name, app, run, waiting, result = job
        keys = {(name, app), (name, None)}
        strict = name in AGGREGATES or not needed.isdisjoint(keys)
        failed = result in BAD or (strict and result != 'SUCCESS')
        replacement = newer.get(run)
        if replacement:
            if replacement['status'] != 'completed':
                pending.append((name, str(replacement['id'])))
                continue
            if (name, app, str(replacement['id'])) in seen:
                continue  # evaluate only the replacement job
            if strict:
                bad.append((name, None))  # no passing job, and rerunning the old run cannot help
            elif failed and replacement.get('conclusion') != 'success':
                bad.append((name, run))
            continue
        missing -= keys
        if waiting:
            pending.append((name, run))
        elif failed:
            bad.append((name, run))
    pending.extend((name, None) for name, _ in missing)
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
    """Union of (context, app id or None for any source) from protection and active branch rules."""
    path = 'repos/{owner}/{repo}' if not repo else f'repos/{repo}'
    branch = quote(base, safe='')
    done = gh(['api', f'{path}/branches/{branch}/protection/required_status_checks'], check=False)
    needed = set()
    if done.returncode:
        if 'HTTP 404' not in done.stderr or not ('Branch not protected' in done.stderr or
                                                'Required status checks not enabled' in done.stderr):
            return None
    else:
        protection = json.loads(done.stdout)
        needed.update((item['context'], item.get('app_id')) for item in protection.get('checks', []))
        # Older protection responses only have contexts. Never weaken a pin with its legacy duplicate.
        needed.update((name, None) for name in set(protection['contexts']) - {name for name, _ in needed})
    done = gh(['api', f'{path}/rules/branches/{branch}', '--paginate', '--slurp'], check=False)
    if done.returncode:
        return None
    for page in json.loads(done.stdout):
        for rule in page:
            if rule['type'] == 'required_status_checks':
                for item in rule['parameters']['required_status_checks']:
                    needed.add((item['context'], item.get('integration_id')))
    return {(name, None if app == -1 else app) for name, app in needed}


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
    needed, lookups = None, 0
    shown, cancelled = None, set()
    while True:
        data = view(number, repo)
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
        if data.get('mergeable') == 'CONFLICTING':
            say(f'#{number} conflicts with its base: rebase it first')
            return 2
        if needed is None:
            needed = required(repo, base)
            lookups += 1
            if needed is None and lookups >= 3:
                say('cannot read the required checks of the base branch: retry later')
                return 3
        items = rollup(repo, data['headRefOid'])
        waiting_jobs, bad = checks(items, repo, data['headRefOid'], number, needed or set())
        pending = list(dict.fromkeys(name for name, _ in waiting_jobs))
        if not items and not args.allow_no_checks:
            pending.append('(no checks reported yet)')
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
        if pending:
            held = {item['name'] for item in items if item.get('status') not in (None, 'IN_PROGRESS', 'COMPLETED')}
            waiting = ', '.join(f'{name} (queued)' if name in held else name
                                for name in ([n for n in pending if n not in AGGREGATES] or pending))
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
        check_base(view(number, repo, 'baseRefName'), base, number)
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
    parser.add_argument('--base', help='base branch seen at review (default: the first base observed)')
    parser.add_argument('--no-merge', action='store_true', help='only wait for green checks')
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
    try:
        return land(args)
    except (RuntimeError, OSError, ValueError) as error:
        print(f'pr-land: {error}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
