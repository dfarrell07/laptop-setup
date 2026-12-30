#!/usr/bin/env python3
"""The bar's AI field with quota: every subscription, the idle ones too, as "NAME LEFT×AGENTS".

Usage: delegate tokens --json | bar-tokens.py "Claude 2 Codex 1" RUNS_DIR. Prints COLOR<tab>LABEL (COLOR empty, warn or
bad). LEFT is the % left of the weekly or longer window, or of a shorter one that is lower and under 20 ("h"). AGENTS
counts the terminals' agents (on the machine's own accounts: "work" on a work machine, else "personal") and the delegate runs in RUNS_DIR. "!": behind an even
spend, quota that will lapse unless more is delegated there. "?": no reading from the last 2 hours. Exit 1, printing
nothing, when there is no report: the bar keeps its plain counts.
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
            for number, target in enumerate(data['targets'], 1):
                if not (run / f'{number}.status').exists():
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
    for account in report['accounts']:
        target = account['target']
        tool = TOOLS.get(target.partition(':')[0], (None, None))[1]
        agents = runs.get(target, 0) + (local.get(tool, 0) if target.partition(':')[2] == profile else 0)
        pools = [p for p in account.get('pools') or [] if p.get('left') is not None and p.get('reset')]
        if not pools or (account.get('age') or 0) > 7200 or any(p['reset'] <= now for p in pools):
            words.append(f'{name(target)} ?×{agents}')
            continue
        long = max(pools, key=lambda p: p.get('window') or 0)
        low = min(pools, key=lambda p: p['left'])
        short = low is not long and low['left'] < 20
        left = (low if short else long)['left']
        behind = left > 0 and any(p.get('state') == 'behind' for p in account.get('plan') or [])
        words.append(f"{name(target)} {left:.0f}{'h' if short else ''}×{agents}{'!' if behind else ''}")
        if behind:
            # nobody on it and it lapses within two days
            color = 'bad' if not agents and long['reset'] - now < 48 * 3600 else color or 'warn'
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
