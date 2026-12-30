"""How the desktop widgets read one account of `delegate tokens --json` (files/widgets/collect.py)."""


def reading(account, now):
    """What tk's account entry says about its quota, or None for nothing. "shown" (the pool whose figure to say), "long" (the longest one that runs), "behind", "unstarted", "lapses", "refilled" (only a shorter window was read since the long one reset) and "stale"."""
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
        return {'shown': low, 'long': max(live, key=lambda p: p.get('window') or 0),
                'behind': False, 'unstarted': False, 'lapses': False, 'refilled': True, 'stale': stale}
    short = low is not long and low['left'] < 20
    window = long.get('window') or 0
    states = {p.get('state') for p in account.get('plan') or []}
    # an empty short window that outlasts the long one leaves no way to spend it
    shut = any(p['left'] <= 0 and p['reset'] >= long['reset'] for p in live if p is not long)
    open_ = long['left'] > 0 and not shut
    # a full window that starts now: nobody has used it (tk's own rule, with its 2 minutes of slack)
    untouched = window >= 7 * 86400 and long['left'] >= 100 and long['reset'] - now >= window - 120
    # tk plans weeks only: pace the other long windows here, with its 5 point band
    lag = window >= 7 * 86400 and 1 - (long['reset'] - now) / window - (1 - long['left'] / 100) > 0.05
    shown = low if short else long
    # the short limit is used up and opens only after the long one resets: what the long one has left is lost
    lapses = bool(shut and long['left'] > 0)
    return {'shown': shown, 'long': long,
            'behind': open_ and ('behind' in states or lag), 'unstarted': open_ and ('unstarted' in states or untouched),
            'lapses': lapses, 'refilled': False, 'stale': stale}
