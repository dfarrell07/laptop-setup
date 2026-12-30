#!/usr/bin/env python3
"""The bar's AI field with quota: every subscription, the idle ones too, as "NAME LEFT×AGENTS".

Usage: delegate tokens --json | bar-tokens.py "Claude 2 Codex 1" RUNS_DIR. Prints COLOR<tab>LABEL (COLOR empty, warn or
bad). LEFT is the % left of the weekly or longer window, or of a shorter one that is lower and under 20 ("h"). AGENTS
counts the terminals' agents (on the machine's own accounts: "work" on a work machine, else "personal") and the delegate
runs in RUNS_DIR. "!": quota that will lapse unless more is delegated there: behind an even spend, or a week nobody has
started. "?" after LEFT: a reading over 2 hours old; in its place: no reading, or its window has refilled since. A
logged-out subscription is "?" with "!". Exit 1, printing nothing, when there is no report: the bar keeps its plain
counts.
"""
import json
import os
from pathlib import Path
import sys
import time

TOOLS = {'claude': ('CLD', 'Claude'), 'codex': ('CDX', 'Codex'), 'agy': ('GEM', 'Gemini'), 'agy-claude': ('AGC', None)}


def alive(pid):
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (OSError, TypeError, ValueError, OverflowError):
        return False
    return True


def reading(account, now):
    """What tk's account entry says about its quota, or None for nothing. "left", "short" (a shorter window's figure),
    "reset" (of the longest one), "shown" (the pool whose figure that is), "behind", "unstarted" and "stale". The
    widgets read accounts with this too."""
    # a single model's limit says nothing about the account
    pools = [p for p in account.get('pools') or []
             if p.get('model') is None and p.get('left') is not None and p.get('reset')]
    if not pools:
        return None
    long = max(pools, key=lambda p: p.get('window') or 0)
    live = [p for p in pools if p['reset'] > now]
    if not live:
        return None
    low = min(live, key=lambda p: p['left'])
    if long['reset'] <= now:  # refilled since: only a shorter window's figure still says something, and nothing lapses
        return {'left': low['left'], 'short': True, 'reset': low['reset'], 'shown': low,
                'behind': False, 'unstarted': False, 'stale': (account.get('age') or 0) > 7200}
    short = low is not long and low['left'] < 20
    window = long.get('window') or 0
    states = {p.get('state') for p in account.get('plan') or []}
    # an empty short window that outlasts the long one leaves no way to spend it
    open_ = long['left'] > 0 and not any(p['left'] <= 0 and p['reset'] >= long['reset'] for p in live if p is not long)
    # a full window that starts now: nobody has used it (tk's own rule, with its 2 minutes of slack)
    untouched = window >= 7 * 86400 and long['left'] >= 100 and long['reset'] - now >= window - 120
    # tk plans weeks only: pace the other long windows here, with its 5 point band
    lag = window >= 7 * 86400 and 1 - (long['reset'] - now) / window - (1 - long['left'] / 100) > 0.05
    shown = low if short else long
    return {'left': shown['left'], 'short': short, 'reset': long['reset'], 'shown': shown, 'long_left': long['left'],
            'behind': open_ and ('behind' in states or lag), 'unstarted': open_ and ('unstarted' in states or untouched),
            'stale': (account.get('age') or 0) > 7200}


def delegated(runs):
    """{target: agents} of the delegate runs still going: no "done" file, supervisor alive, no status for the target."""
    counts = {}
    for plan in runs.glob('*/plan.json'):
        run = plan.parent
        if (run / 'done').exists():
            continue
        try:
            data = json.loads(plan.read_text())
            if not alive(data['pid']):
                continue
            going = [t for n, t in enumerate(data['targets'], 1) if not (run / f'{n}.status').exists()]
            for target in going[:1] if data.get('chain') else going:  # a chain runs one at a time
                counts[target] = counts.get(target, 0) + 1
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return counts


def name(target):
    tool, _, profile = target.partition(':')
    short = TOOLS.get(tool, (tool[:3].upper(), None))[0]
    return short + {'personal': '', 'work': 'w'}.get(profile, profile.replace('personal', ''))


def field(report, local, runs, now):
    """(color, label) from the tk report, the terminals' agents by tool name and the delegate runs by target."""
    words, color = [], ''
    # not the report's "own": that is the account of the session asking, and the bar is in none
    profile = 'work' if str(report.get('machine', '')).startswith('work') else 'personal'
    out = {entry['target']: None for entry in report.get('unauthenticated') or []}
    for account in [*report['accounts'], *({'target': target, 'out': True} for target in out)]:
        target = account['target']
        tool = TOOLS.get(target.partition(':')[0], (None, None))[1]
        agents = runs.get(target, 0) + (local.get(tool, 0) if target.partition(':')[2] == profile else 0)
        quota = reading(account, now)
        if quota is None:
            mark = '!' if account.get('out') else ''
            figure = '?'
        else:
            lapsing = quota['behind'] or (quota['unstarted'] and not agents)
            mark = '!' if lapsing else ''
            figure = f"{quota['left']:.0f}{'h' if quota['short'] else ''}{'?' if quota['stale'] else ''}"
        words.append(f'{name(target)} {figure}×{agents}{mark}')
        if mark:
            # nobody on it and it lapses within two days
            soon = quota is not None and not agents and quota['reset'] - now < 48 * 3600
            color = 'bad' if soon else color or 'warn'
    if not words:
        raise ValueError('no accounts')
    return color, ' '.join(['AI', *words])


def main(argv):
    words = argv[1].split()
    local = {tool: int(count) for tool, count in zip(words[::2], words[1::2]) if count.isdigit()}
    try:
        color, label = field(json.load(sys.stdin), local, delegated(Path(argv[2])), time.time())
    except (ValueError, KeyError, TypeError, AttributeError):
        return 1
    print(f'{color}\t{label}')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
