"""How the desktop widgets read one account of `delegate tokens --json` (files/widgets/collect.py)."""


def reading(account, now):
    """What tk's account entry says about its quota, or None for nothing. "left", "short" (a shorter window's figure),
    "reset" (of the longest one), "shown" (the pool whose figure that is), "behind", "unstarted", "stale" and, while
    the longest window runs, "long_left" and "long_name"."""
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
    stale = (account.get('age') or 0) > 7200
    if long['reset'] <= now:  # refilled since: only a shorter window's figure still says something, and nothing lapses
        return {'left': low['left'], 'short': True, 'reset': low['reset'], 'shown': low,
                'behind': False, 'unstarted': False, 'stale': stale}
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
            'long_name': 'month' if window > 7 * 86400 else 'week',
            'behind': open_ and ('behind' in states or lag), 'unstarted': open_ and ('unstarted' in states or untouched),
            'stale': stale}
