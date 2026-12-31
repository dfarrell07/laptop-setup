"""How the desktop widgets read one account of `delegate tokens --json` (files/widgets/collect.py)."""


def reading(account, now):
    """The longest live account pool, whether a longer one has reset since the reading, and its age flag."""
    # a single model's limit says nothing about the account
    pools = [p for p in account.get('pools') or []
             if p.get('model') is None and p.get('left') is not None and p.get('reset')]
    if not pools:
        return None
    long = max(pools, key=lambda p: p.get('window') or 0)
    live = [p for p in pools if p['reset'] > now]
    if not live:
        return None
    return {'long': max(live, key=lambda p: p.get('window') or 0),
            'refilled': long['reset'] <= now, 'stale': (account.get('age') or 0) > 7200}
