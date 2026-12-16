#!/usr/bin/env python3
"""agent-review: the human review list, one curated list of what waits for Daniel (docs/agent-review.md).

  agent-review add [--file F]          add (or update) one item: a JSON object on stdin or in F
  agent-review list [--all] [--json]   ranked open items (--all: closed ones too)
  agent-review show ID [--json]        one item with its event history
  agent-review resolve ID --outcome done|declined|superseded --note TEXT
  agent-review digest                  plain text: counts by kind, the top three, the ranked list

Events live in the shared notes store (`agent-notes`, area `review`); the state of each item is folded from its events here.
The CLI is the only intended writer of events (any agent running as the same user can still append, so the read side checks
everything). Every text field is checked on write; on read an item or update that `add` would have refused is left out, and what
is shown is filtered to printable characters. Item text is data: it is never run, and the terminal only ever sees plain
printable text.
Python 3.9 standard library only.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
import unicodedata

AREA = 'review'
KINDS = ('decision', 'approval', 'review', 'step', 'send-lgtm', 'post-comment', 'approve-push', 'open-PR', 'merge-order',
         'other-human-step')
# kinds only the owner may close (a signed answer or a mechanically checked state change, slice 3); the CLI refuses resolve
OWNER_CLOSED = ('decision', 'approval')
NEEDS = ('touch', 'root', 'browser', 'in-person', 'decide', 'read')
ACTS = ('owner-ok', 'owner-does')
OUTCOMES = ('done', 'declined', 'superseded')
EVENTS = ('item', 'update', 'verify', 'answer', 'intent', 'resolve', 'drop')
VERIFY_STATUS = ('ok', 'stale', 'not-ready', 'needs-info')
VISIBILITY = ('public', 'pointer')
WARN_OPEN, HARD_OPEN = 25, 50
UNVERIFIED_DAYS = 7
MIN_CONTEXT = 80
MAX_PAYLOAD = 60000
SECRET = re.compile(r'(-----BEGIN [A-Z ]*PRIVATE KEY-----|\bgh[pousr]_[A-Za-z0-9]{20,}|\bAKIA[0-9A-Z]{16}\b|\bxox[abprs]-[A-Za-z0-9-]{10,}'
                    r'|\bsk-[A-Za-z0-9]{20,}|\bglpat-[A-Za-z0-9_-]{20,}|(?i:password|token|secret)\s*[:=]\s*\S{8,})')
BLANKS = '\u2800\u3164\u1160\u115f'
ID = re.compile(r'[a-z0-9][a-z0-9-]{0,63}')
DATE = re.compile(r'\d{4}-\d{2}-\d{2}')

# field -> (maximum length, whether text may span lines)
TEXT_LIMITS = {'title': (100, False), 'ask': (200, False), 'recommendation': (300, False), 'ready_evidence': (400, False),
               'context': (1500, True), 'why_now': (300, False), 'unblocks': (300, False), 'evidence': (600, True),
               'action': (1500, True), 'header': (300, False), 'still_valid': (300, False), 'pinned_to': (200, False),
               'owner_session': (80, False), 'deadline': (40, False), 'limits': (400, False)}
REQUIRED = ('id', 'title', 'kind', 'needs', 'ready_evidence', 'context', 'options', 'recommendation', 'cost_to_decide', 'recheck_by')
OPTION_FIELDS = ('what', 'cost', 'risk', 'reversible')


class ReviewError(Exception):
    """A refusal the caller can fix: the message says how."""


def text_ok(value, limit, multiline, name):
    if not isinstance(value, str):
        raise ReviewError(f'{name}: must be text')
    if unicodedata.normalize('NFC', value) != value:
        raise ReviewError(f'{name}: not NFC-normalised')
    if len(value) > limit:
        raise ReviewError(f'{name}: longer than {limit} characters')
    for char in value:
        if multiline and char == '\n':
            continue
        category = unicodedata.category(char)
        if category[0] == 'C' or category in ('Zl', 'Zp') or (category == 'Zs' and char != ' ') or char in BLANKS:
            raise ReviewError(f'{name}: control, format or blank-lookalike character U+{ord(char):04X}')
    if SECRET.search(value):
        raise ReviewError(f'{name}: looks like a secret; the list holds no secrets, only pointers')
    return value


def clean(value, limit=300, multiline=False):
    """Display text read back from the store: printable characters only, whatever was written. A newline passes only where
    the caller says the field is multi-line; blank-lookalike characters are shown as `?`."""
    text = value if isinstance(value, str) else ''
    return ''.join(ch if ((ch.isprintable() and ch not in BLANKS) or (multiline and ch == '\n')) else '?' for ch in text)[:limit]


def validate(item, today=None, reading=False):
    """The full check for `item` and `update` payloads (the mutable fields only); returns a normalised copy. `reading`: the
    payload came out of the store, so a `recheck_by` in the past is only a trust flag, not a refusal."""
    if not isinstance(item, dict):
        raise ReviewError('item: must be a JSON object')
    today = today or datetime.date.today()
    missing = [k for k in REQUIRED if item.get(k) in (None, '', [])]
    if missing:
        raise ReviewError('missing: ' + ', '.join(missing))
    out = {}
    if not isinstance(item['id'], str) or not ID.fullmatch(item['id']):
        raise ReviewError('id: lowercase letters, digits and hyphens, at most 64')
    out['id'] = item['id']
    for name, (limit, multiline) in TEXT_LIMITS.items():
        if item.get(name) not in (None, ''):
            out[name] = text_ok(item[name], limit, multiline, name)
    if item['kind'] not in KINDS:
        raise ReviewError('kind: one of ' + ', '.join(KINDS))
    out['kind'] = item['kind']
    needs = item['needs']
    if not isinstance(needs, list) or not needs or any(n not in NEEDS for n in needs):
        raise ReviewError('needs: a list from ' + ', '.join(NEEDS))
    out['needs'] = list(needs)
    if len(out['context']) < MIN_CONTEXT:
        raise ReviewError(f'context: at least {MIN_CONTEXT} characters, self-contained for a reader with no history')
    options = item['options']
    if not isinstance(options, list) or not options or len(options) > 6:
        raise ReviewError('options: one to six, each with what, cost and risk')
    out['options'] = []
    for index, option in enumerate(options):
        if not isinstance(option, dict) or any(not option.get(k) for k in ('what', 'cost', 'risk')):
            raise ReviewError(f'options[{index}]: what, cost and risk are required')
        out['options'].append({k: text_ok(option[k], 200, False, f'options[{index}].{k}') for k in OPTION_FIELDS if option.get(k)})
    if out['kind'] in OWNER_CLOSED and not any(o['what'].lower().startswith(('do nothing', 'nothing')) for o in out['options']):
        raise ReviewError('options: a decision lists "do nothing" as an option, with what happens')
    cost = item['cost_to_decide']
    if not isinstance(cost, int) or isinstance(cost, bool) or not 0 <= cost <= 600:
        raise ReviewError('cost_to_decide: whole minutes, 0 to 600')
    out['cost_to_decide'] = cost
    if not isinstance(item['recheck_by'], str) or not DATE.fullmatch(item['recheck_by']):
        raise ReviewError('recheck_by: a date, YYYY-MM-DD')
    try:
        recheck = datetime.date.fromisoformat(item['recheck_by'])
    except ValueError:
        raise ReviewError('recheck_by: not a real date') from None
    if recheck < today and not reading:
        raise ReviewError('recheck_by: already past')
    out['recheck_by'] = item['recheck_by']
    for name in ('blocks', 'depends_on', 'links'):
        value = item.get(name, [])
        if not isinstance(value, list) or len(value) > 10:
            raise ReviewError(f'{name}: a list of at most 10 entries')
        out[name] = [text_ok(v, 200, False, name) for v in value]
    out['acts'] = item.get('acts', 'owner-does')
    out['visibility'] = item.get('visibility', 'public')
    if out['acts'] not in ACTS:
        raise ReviewError('acts: ' + ' or '.join(ACTS))
    if out['visibility'] not in VISIBILITY:
        raise ReviewError('visibility: ' + ' or '.join(VISIBILITY))
    return out


def norm_title(title):
    return re.sub(r'[\W_]+', ' ', title.casefold()).strip() if isinstance(title, str) else ''


def fingerprint(item):
    return hashlib.sha256(norm_title(item.get('title')).encode()).hexdigest()[:16]


# ---- store ---------------------------------------------------------------------------------------------------------------------


class MemoryStore:
    """Tests and dry runs: events in a list, with the fields `agent-notes read --json` gives."""

    def __init__(self, author='tester'):
        self.events, self.author = [], author

    def append(self, item_id, event, payload):
        counter = len(self.events) + 1
        self.events.append({'event_id': f'{self.author}-{counter}', 'author': self.author, 'counter': counter,
                            'ts': int(datetime.datetime.now(datetime.timezone.utc).timestamp()), 'area': AREA, 'id': item_id,
                            'event': event, 'ref': None, 'payload': payload, 'sig': 'ok'})
        return self.events[-1]['event_id']

    def read(self):
        return list(self.events)


class NotesStore:
    """The shared notes store, through the `agent-notes` command (exit 0 written or spooled, 3 refused, 4 not configured or spool full, 2 usage)."""

    def __init__(self, command=None):
        self.command = command or os.environ.get('AGENT_NOTES') or 'agent-notes'

    def run(self, args, data=None):
        try:
            return subprocess.run([self.command] + args, input=data, capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.SubprocessError) as exc:
            raise ReviewError(f'agent-notes could not run: {type(exc).__name__}') from None

    def append(self, item_id, event, payload):
        data = json.dumps(payload, ensure_ascii=False)
        if len(data.encode()) > MAX_PAYLOAD:
            raise ReviewError('payload over 60 KB')
        done = self.run(['append', '--area', AREA, '--id', item_id, '--event', event], data)
        if done.returncode == 3:
            raise ReviewError('the notes store refused it: ' + clean(done.stderr.strip(), 200))
        if done.returncode == 4:
            raise ReviewError('the notes store is not set up here or its spool is full, nothing was written: '
                              + clean(done.stderr.strip(), 200))
        if done.returncode:
            raise ReviewError(f'agent-notes append exited {done.returncode}: ' + clean(done.stderr.strip(), 200))
        return done.stdout.strip()

    def read(self):
        done = self.run(['read', '--area', AREA, '--json'])
        if done.returncode:
            raise ReviewError(f'agent-notes read exited {done.returncode}: ' + clean(done.stderr.strip(), 200))
        said = ' | '.join(clean(part, 150) for part in done.stderr.strip().split('\n') if part.strip())
        if said:
            print('agent-review: agent-notes said: ' + said[:400], file=sys.stderr)
        events = []
        for line in done.stdout.split('\n'):
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(event, dict) and event.get('sig') == 'ok':
                events.append(event)
        return events


# ---- fold ----------------------------------------------------------------------------------------------------------------------


def parse_ts(value):
    """An event time: whole seconds since the epoch, as `agent-notes read` gives them (anything else is None)."""
    if type(value) is not int or not 0 <= value <= 253402300799:
        return None
    return datetime.datetime.fromtimestamp(value, datetime.timezone.utc)


def iso(value):
    when = parse_ts(value)
    return when.strftime('%Y-%m-%d %H:%M UTC') if when else '?'


def brief(event):
    """What the history keeps of an event: its kind, time, author and counter, as plain checked values (never the payload)."""
    return {'event': event.get('event'), 'ts': stamp(event.get('ts')), 'counter': num(event.get('counter')),
            'author': clean(event.get('author'), 40)}


def stamp(value):
    """A stored event time that is a real one, else None (shown as `?`, never as 1970)."""
    return value if parse_ts(value) else None


def num(value):
    return value if type(value) is int else 0


def read_fields(ident, payload):
    """A stored `item` or `update` payload as `validate` would have accepted it (bar a past recheck_by), or None: whatever
    `add` would have refused is not on the list, so the display code below only ever sees well-typed, checked fields."""
    try:
        fields = validate(payload, reading=True)
    except ReviewError:
        return None
    except (TypeError, ValueError, AttributeError, RecursionError):
        return None
    return fields if fields['id'] == ident else None


def fold(events):
    """State per item id from its events: open (item/update), the last verify, closed (resolve/drop). Unsupported or
    malformed events are skipped; `answer` and `intent` are kept in the history but never act (signed answers: slice 3).
    Events are ordered by time, author and counter. The `kind` an item was created with stays; a `resolve` or `drop` never
    closes a kind the owner closes (OWNER_CLOSED) until slice 3 gives it a checked source."""
    items = {}
    for event in sorted((e for e in events if isinstance(e, dict)), key=lambda e: (num(e.get('ts')), str(e.get('author', '')),
                                                                                    num(e.get('counter')), str(e.get('event_id', '')))):
        kind, ident, payload = event.get('event'), event.get('id'), event.get('payload')
        if kind not in EVENTS or not isinstance(ident, str) or not isinstance(payload, dict):
            continue
        state = items.get(ident)
        if kind == 'item':
            fields = read_fields(ident, payload)
            if state is None and fields is not None:
                items[ident] = {'id': ident, 'fields': fields, 'created': stamp(event.get('ts')), 'author': clean(event.get('author'), 40),
                                'verify': None, 'closed': None, 'history': [brief(event)]}
            continue
        if state is None:
            continue
        state['history'].append(brief(event))
        if kind == 'update' and not state['closed']:
            fields = read_fields(ident, payload)
            if fields is not None and fields['kind'] == state['fields']['kind']:
                state['fields'] = fields
        elif kind == 'verify' and payload.get('status') in VERIFY_STATUS:
            state['verify'] = {'status': payload['status'], 'ts': stamp(event.get('ts')), 'note': clean(payload.get('note'), 300),
                               'evidence': clean(payload.get('evidence'), 300)}
        elif kind in ('resolve', 'drop') and not state['closed'] and state['fields']['kind'] not in OWNER_CLOSED:
            outcome = payload.get('outcome', 'done' if kind == 'resolve' else 'superseded')
            if outcome in OUTCOMES:
                state['closed'] = {'event': kind, 'outcome': outcome, 'note': clean(payload.get('note'), 300),
                                   'ts': stamp(event.get('ts')), 'by': clean(event.get('author'), 40)}
    return items


def open_items(items):
    return [s for s in items.values() if not s['closed']]


def trust(state, now):
    """How far the item can be trusted: stale/not-ready from a verifier, unverified when old or past recheck_by."""
    verify = state['verify']
    recheck = state['fields'].get('recheck_by', '')
    if verify and verify['status'] in ('stale', 'not-ready', 'needs-info'):
        return verify['status']
    when = parse_ts(verify['ts']) if verify else None
    if not when or (now - when).days >= UNVERIFIED_DAYS or (DATE.fullmatch(recheck or '') and recheck < now.date().isoformat()):
        return 'unverified'
    return 'ok'


def rank(items, now=None):
    """Most blocking first, then cheapest to decide, then oldest; items waiting on an open item go to the end."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    open_ids = {s['id'] for s in open_items(items)}
    rows = []
    for state in open_items(items):
        fields = state['fields']
        waiting = any(d in open_ids for d in fields.get('depends_on', []) if isinstance(d, str))
        created = parse_ts(state['created']) or now
        rows.append(((waiting, -len(fields.get('blocks', [])), fields.get('cost_to_decide', 999), created), state, waiting))
    rows.sort(key=lambda r: r[0])
    return [(state, waiting) for _, state, waiting in rows]


def age(state, now):
    created = parse_ts(state['created'])
    if not created:
        return '?'
    days = (now - created).days
    return f'{days}d' if days else f'{int((now - created).total_seconds() // 3600)}h'


def line(state, waiting, now):
    fields = state['fields']
    flags = trust(state, now)
    parts = [clean(state['id'], 64), clean(fields.get('kind'), 20), '/'.join(clean(n, 12) for n in fields.get('needs', [])),
             age(state, now), f"{clean(str(fields.get('cost_to_decide', '?')), 6)}min", f"blocks {len(fields.get('blocks', []))}", flags]
    if waiting:
        parts.append('waiting on another item')
    return ' | '.join(parts) + '\n    ' + clean(fields.get('title'), 100)


def digest(items, now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc)
    ranked = rank(items, now)
    out = []
    if not ranked:
        return 'Nothing waits for review.'
    counts = {}
    for state, _ in ranked:
        kind = clean(state['fields'].get('kind'), 20)
        counts[kind] = counts.get(kind, 0) + 1
    head = f'{len(ranked)} open: ' + ', '.join(f'{n} {k}' for k, n in sorted(counts.items()))
    if len(ranked) >= HARD_OPEN:
        head += f' (over the {HARD_OPEN}-item cap: resolve or merge before adding more)'
    elif len(ranked) > WARN_OPEN:
        head += f' (over {WARN_OPEN}: resolve or merge some)'
    out.append(head)
    ready = [(s, w) for s, w in ranked if not w][:3]
    if ready:
        out.append('Top: ' + '; '.join(f"{clean(s['id'], 64)} ({clean(s['fields'].get('title'), 60)})" for s, _ in ready))
    out.append('')
    unverified = [(s, w) for s, w in ranked if trust(s, now) != 'ok']
    for state, waiting in ranked:
        out.append(line(state, waiting, now))
    if unverified:
        out.append(f'\n{len(unverified)} not verified ok in the last {UNVERIFIED_DAYS} days: check before trusting.')
    return '\n'.join(out)


def show(state, now):
    fields = state['fields']
    lines = [f"{clean(fields.get('title'), 100)}  [{clean(state['id'], 64)}]",
             f"kind {clean(fields.get('kind'), 20)}, needs {', '.join(clean(n, 12) for n in fields.get('needs', []))}, "
             f"{fields.get('cost_to_decide', '?')} min, trust {trust(state, now)}, age {age(state, now)}",
             '', clean(fields.get('context'), 1500, True), '']
    for index, option in enumerate(fields.get('options', []), 1):
        lines.append(f"  {index}. {clean(option.get('what'), 200)} (cost: {clean(option.get('cost'), 200)}; "
                     f"risk: {clean(option.get('risk'), 200)})")
    lines += ['', f"Recommendation: {clean(fields.get('recommendation'), 300)}", f"Evidence: {clean(fields.get('ready_evidence'), 400)}",
              f"Recheck by: {clean(fields.get('recheck_by'), 12)}"]
    if state['closed']:
        lines.append(f"Closed ({clean(state['closed']['outcome'], 20)}): {clean(state['closed']['note'], 300)}")
    lines.append('\nHistory:')
    for event in state['history']:
        lines.append(f"  {clean(iso(event.get('ts')), 32)} {clean(event.get('event'), 12)} by {clean(event.get('author'), 40)}")
    return '\n'.join(lines)


# ---- commands ------------------------------------------------------------------------------------------------------------------


def same_title(items, item, own_id):
    """The id of another open item with the same normalised title (none for a title that normalises to nothing)."""
    wanted = norm_title(item['title'])
    if not wanted:
        return None
    for other in open_items(items):
        if other['id'] != own_id and norm_title(other['fields'].get('title')) == wanted:
            return other['id']
    return None


def cmd_add(store, raw):
    try:
        payload = json.loads(raw)
    except ValueError:
        raise ReviewError('add: input is not JSON') from None
    item = validate(payload)
    items = fold(store.read())
    existing = items.get(item['id'])
    if existing and not existing['closed']:
        if item['kind'] != existing['fields']['kind']:
            raise ReviewError(f"{item['id']} is a {existing['fields']['kind']}: its kind cannot change, use a new id")
        clash = same_title(items, item, item['id'])
        if clash:
            raise ReviewError(f'same title as open item {clash}: update that one (use its id)')
        store.append(item['id'], 'update', item)
        return f"updated {item['id']}", []
    if existing:
        raise ReviewError(f"{item['id']} is closed ({clean(existing['closed']['outcome'], 20)}): use a new id, with the changed state in pinned_to")
    clash = same_title(items, item, None)
    if clash:
        raise ReviewError(f'same title as open item {clash}: update that one (use its id)')
    for state in items.values():
        closed = state['closed']
        if closed and closed['outcome'] == 'declined' and norm_title(item['title']) and fingerprint(state['fields']) == fingerprint(item) and \
                state['fields'].get('pinned_to') == item.get('pinned_to'):
            raise ReviewError(f"declined before as {state['id']}: change pinned_to if the situation changed")
    store.append(item['id'], 'item', item)
    count = len(open_items(items)) + 1
    warnings = []
    if count >= HARD_OPEN:
        warnings.append(f'{count} items open, over the cap of {HARD_OPEN}: it landed, resolve or merge items now')
    elif count > WARN_OPEN:
        warnings.append(f'{count} items open, over {WARN_OPEN}: resolve or merge some')
    return f"added {item['id']}", warnings


def cmd_resolve(store, ident, outcome, note):
    items = fold(store.read())
    state = items.get(ident)
    if not state:
        raise ReviewError(f'no item {ident}')
    if state['closed']:
        raise ReviewError(f'{ident} is already closed')
    if state['fields'].get('kind') in OWNER_CLOSED:
        raise ReviewError(f"{ident} is a {state['fields']['kind']}: only a signed owner answer or a checked state change closes it")
    store.append(ident, 'resolve', {'outcome': outcome, 'note': text_ok(note, 300, False, 'note')})
    return f'resolved {ident} ({outcome})'


def main(argv=None, store=None, stdin=None):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    sub = parser.add_subparsers(dest='command', required=True)
    add = sub.add_parser('add')
    add.add_argument('--file')
    lst = sub.add_parser('list')
    lst.add_argument('--all', action='store_true')
    lst.add_argument('--json', action='store_true')
    sh = sub.add_parser('show')
    sh.add_argument('id')
    sh.add_argument('--json', action='store_true')
    res = sub.add_parser('resolve')
    res.add_argument('id')
    res.add_argument('--outcome', choices=OUTCOMES, required=True)
    res.add_argument('--note', required=True)
    sub.add_parser('digest')
    args = parser.parse_args(argv)
    store = store or NotesStore()
    now = datetime.datetime.now(datetime.timezone.utc)
    try:
        if args.command == 'add':
            try:
                raw = open(args.file).read() if args.file else (stdin or sys.stdin).read()
            except (OSError, UnicodeError) as exc:
                raise ReviewError(f'add: cannot read the input: {type(exc).__name__}') from None
            message, warnings = cmd_add(store, raw)
            print(message)
            for warning in warnings:
                print(f'agent-review: {warning}', file=sys.stderr)
        elif args.command == 'resolve':
            print(cmd_resolve(store, args.id, args.outcome, args.note))
        elif args.command == 'digest':
            print(digest(fold(store.read()), now))
        elif args.command == 'list':
            items = fold(store.read())
            if args.json:
                states = [s for s, _ in rank(items, now)] + ([s for s in items.values() if s['closed']] if args.all else [])
                print(json.dumps([{'id': s['id'], 'fields': s['fields'], 'trust': trust(s, now), 'closed': s['closed']} for s in states],
                                 indent=1, allow_nan=False))
            else:
                ranked = rank(items, now)
                print('\n'.join(line(s, w, now) for s, w in ranked) or 'Nothing waits for review.')
                if args.all:
                    for state in items.values():
                        if state['closed']:
                            print(f"closed: {clean(state['id'], 64)} ({clean(state['closed']['outcome'], 20)})")
        elif args.command == 'show':
            state = fold(store.read()).get(args.id)
            if not state:
                raise ReviewError(f'no item {args.id}')
            print(json.dumps(state, indent=1, allow_nan=False) if args.json else show(state, now))
    except ReviewError as exc:
        print(f'agent-review: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
