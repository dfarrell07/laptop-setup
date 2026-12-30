#!/usr/bin/env python3
"""agent-review: the human review list, one curated list of what waits for Daniel (docs/agent-review.md).

  agent-review add [--file F]          add (or update) one item: a JSON object on stdin or in F
  agent-review list [--all] [--json]   ranked open items (--all: closed ones too)
  agent-review show ID [--json]        one item with its event history
  agent-review resolve ID --outcome done|declined|superseded --note TEXT
  agent-review digest                  plain text: counts by kind, the top three, the ranked list
  agent-review answer ID --option N --key KEY [--note T]   the owner's answer, signed with a touch key
  agent-review verify [ID ...]         check open items against live state (pinned pull requests, dependencies)
  agent-review nudge                   one line of counts for a session's start; silent with nothing open

Events live in the shared notes store (`agent-notes`, area `review`); the state of each item is folded from its events here.
The CLI is the only intended writer of events (any agent running as the same user can still append, so the read side checks
everything). Every text field is checked on write; on read an item or update that `add` would have refused is left out, and what
is shown is filtered to printable characters. Item text is data: it is never run, and the terminal only ever sees plain
printable text.
Python 3.9 standard library only.
"""
import argparse
import base64
import binascii
import datetime
import hashlib
import json
import os
import re
import signal
import struct
import subprocess
import sys
import tempfile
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
                    r'|\bxapp-\d-[A-Za-z0-9-]{10,}|\bsk-(?:ant|proj|svcacct|admin)-[A-Za-z0-9_-]{20,}|\bsk-[A-Za-z0-9]{20,}|\bglpat-[A-Za-z0-9_-]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}'
                    r'|\b(?i:bearer)\s+(?:(?=[A-Za-z0-9._~+=-]*\d)[A-Za-z0-9._~+=-]{20,}|(?=[A-Za-z0-9+/=_-]*\d)[A-Za-z0-9+/=_-]{20,}(?!\.?[A-Za-z0-9_~+/=-]))|(?i:password|token|secret)\s*[:=]\s*\S{8,})')
BLANKS = '\u2800\u3164\u1160\u115f'
ID = re.compile(r'[a-z0-9][a-z0-9-]{0,63}')
ANSWER_NS = 'agent-review'  # ssh-keygen -Y namespace and allowed-signers principal
SIGNERS = '~/.config/laptop-setup/review-signers'  # written by the claude role from agent_swarm_allowed_signers
SK_TYPE = 'sk-ssh-ed25519@openssh.com'
SIGNER_LINE = re.compile(r'agent-review namespaces="agent-review" sk-ssh-ed25519@openssh\.com AAAA[A-Za-z0-9+/]+={0,3}( [ -~]{1,100})?')
MAX_SIGNATURE = 4000
NUDGE_SECONDS = 7  # the whole nudge, under the SessionStart hook's 10s
PIN = re.compile(r'([A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*)#([1-9][0-9]{0,6})(?:@([0-9a-f]{7,40}))?')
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


# ---- signed answers ------------------------------------------------------------------------------------------------------------


def answer_message(ident, revision, fields, option, note, at):
    """What the owner signs: the answer, the item as it is and its revision (the event that last changed it), so an answer
    never carries over to changed content, not even to content changed and then changed back."""
    body = json.dumps([ident, revision, fields, option, note, at], sort_keys=True, ensure_ascii=True, separators=(',', ':'))
    return f'agent-review-answer-v1 sha256:{hashlib.sha256(body.encode()).hexdigest()}\n'.encode()


def _ssh_strings(blob, count):
    out = []
    for _ in range(count):
        if len(blob) < 4 or len(blob) < 4 + struct.unpack('>I', blob[:4])[0]:
            raise ValueError('truncated')
        size = struct.unpack('>I', blob[:4])[0]
        out.append(blob[4:4 + size])
        blob = blob[4 + size:]
    return out, blob


def touch_refusal(armored):
    """None when the signature is a security key's with the user-presence flag set, else why not. `ssh-keygen -Y verify`
    accepts one made without a touch whatever the allowed signers say (agent-swarm reads the flag the same way)."""
    try:
        text = armored.strip().splitlines()
        if not text or text[0] != '-----BEGIN SSH SIGNATURE-----' or text[-1] != '-----END SSH SIGNATURE-----':
            return 'not an SSH signature'
        blob = base64.b64decode(''.join(text[1:-1]), validate=True)
        if blob[:10] != b'SSHSIG\x00\x00\x00\x01':
            return 'not an SSHSIG version 1 signature'
        (public, namespace, _reserved, _hash, signature), rest = _ssh_strings(blob[10:], 5)
        (key_type,), _ = _ssh_strings(public, 1)
        (sig_type, _), tail = _ssh_strings(signature, 2)
    except (ValueError, binascii.Error, struct.error):
        return 'unreadable signature'
    if rest or namespace != ANSWER_NS.encode() or key_type != SK_TYPE.encode() or sig_type != key_type:
        return 'not a touch key signature for agent-review'
    if len(tail) != 5 or not tail[0] & 1:
        return 'the key reported no touch'
    return None


class Signers:
    """The pinned touch keys. A line of any other form (a software key, an option) drops them all."""

    def __init__(self, path=None):
        self.path = os.path.expanduser(path or SIGNERS)

    def lines(self):
        try:
            with open(self.path, encoding='utf-8') as handle:
                text = handle.read(65536)
        except (OSError, UnicodeError):
            return []
        lines = [line.strip() for line in text.split('\n') if line.strip() and not line.lstrip().startswith('#')]
        return lines if all(SIGNER_LINE.fullmatch(line) for line in lines) else []

    def refusal(self, message, signature):
        """None when SIGNATURE is a pinned touch key's, made with a touch, over MESSAGE; else why not. A signature of
        the wrong form starts no process."""
        lines = self.lines()
        if not lines:
            return f'no touch key is pinned in {self.path}'
        if not isinstance(signature, str) or len(signature) > MAX_SIGNATURE or not signature.isascii():
            return 'no signature'
        why = touch_refusal(signature)
        if why:
            return why
        with tempfile.TemporaryDirectory(prefix='agent-review-') as tmp:
            signers, signed = os.path.join(tmp, 'allowed_signers'), os.path.join(tmp, 'answer.sig')
            for path, body in ((signers, '\n'.join(lines) + '\n'), (signed, signature)):
                with open(path, 'w', encoding='utf-8') as handle:
                    handle.write(body)
            try:
                done = subprocess.run(['ssh-keygen', '-Y', 'verify', '-f', signers, '-I', ANSWER_NS, '-n', ANSWER_NS, '-s', signed],
                                      input=message, capture_output=True, timeout=30)
            except (OSError, subprocess.SubprocessError):
                return 'ssh-keygen could not run'
        if done.returncode:
            return 'the signature does not match this answer by a pinned key'
        return None


def ssh_sign(key, message):
    """The armored signature; ssh-keygen's touch and PIN prompts stay on the terminal."""
    try:
        done = subprocess.run(['ssh-keygen', '-Y', 'sign', '-f', key, '-n', ANSWER_NS], input=message, stdout=subprocess.PIPE,
                              timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReviewError(f'ssh-keygen could not sign: {type(exc).__name__}') from None
    if done.returncode:
        raise ReviewError(f'ssh-keygen -Y sign exited {done.returncode}, nothing was written')
    return done.stdout.decode('ascii', 'replace')


def signed_answer(ident, revision, fields, payload, signers):
    """The answer an `answer` payload proves for these fields at this revision, else None."""
    option, note, at = payload.get('option'), payload.get('note', ''), payload.get('at')
    if type(option) is not int or not 1 <= option <= len(fields['options']) or type(at) is not int or not isinstance(note, str):
        return None
    if signers.refusal(answer_message(ident, revision, fields, option, note, at), payload.get('signature')):
        return None
    return {'option': option, 'what': fields['options'][option - 1]['what'], 'note': clean(note, 300)}


def declines(what):
    return what.lower().startswith(('do nothing', 'nothing'))


def take_answer(state, event, signers):
    """Close the item with this `answer` event if its signature holds for the item as it is now."""
    answer = signed_answer(state['id'], state['revision'], state['fields'], event['payload'], signers)
    if answer:
        state['answer'], state['signature'] = answer, event['payload']['signature']
        state['closed'] = {'event': 'answer', 'outcome': 'declined' if declines(answer['what']) else 'answered',
                           'note': clean(f"option {answer['option']}: {answer['what']}"
                                         + (f" ({answer['note']})" if answer['note'] else ''), 300),
                           'ts': stamp(event.get('ts')), 'by': clean(event.get('author'), 40)}


def norm_title(title):
    return re.sub(r'[\W_]+', ' ', title.casefold()).strip() if isinstance(title, str) else ''


# ---- store ---------------------------------------------------------------------------------------------------------------------


class MemoryStore:
    """Tests and dry runs: events in a list, with the fields `agent-notes read --json` gives."""

    def __init__(self, author='tester'):
        self.events, self.author = [], author

    def append(self, item_id, event, payload):
        counter = len(self.events) + 1
        self.events.append({'event_id': f'{self.author}-{counter}', 'author': self.author, 'counter': counter,
                            'ts': int(datetime.datetime.now(datetime.timezone.utc).timestamp()), 'area': AREA, 'id': item_id,
                            'event': event, 'payload': payload, 'sig': 'ok'})
        return self.events[-1]['event_id']

    def read(self):
        return list(self.events)


class NotesStore:
    """The shared notes store, through the `agent-notes` command (exit 0 written or spooled, 3 refused, 4 not configured or spool full, 2 usage)."""

    def __init__(self, command=None, timeout=180):
        self.command = command or os.environ.get('AGENT_NOTES') or 'agent-notes'
        self.timeout = timeout

    def run(self, args, data=None):
        try:
            return subprocess.run([self.command] + args, input=data, capture_output=True, text=True, timeout=self.timeout)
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


def take_resolution(state, event):
    kind, payload = event['event'], event['payload']
    if state['closed'] or state['fields']['kind'] in OWNER_CLOSED:
        return
    outcome = payload.get('outcome', 'done' if kind == 'resolve' else 'superseded')
    if isinstance(outcome, str) and outcome in OUTCOMES:
        state['closed'] = {'event': kind, 'outcome': outcome, 'note': clean(payload.get('note'), 300),
                           'ts': stamp(event.get('ts')), 'by': clean(event.get('author'), 40)}
        state['closed_by'] = event.get('event_id')


def fold(events, signers=None):
    """State per item id from its events: open (item/update), the last verify of what it says now (a `verify` names the
    revision it checked), closed (resolve/drop/answer). Unsupported or
    malformed events are skipped. An `answer` closes an item only when SIGNERS accepts its signature over the item as it is
    then, or as it ends up (another machine's clock may date the change it answers after it); `intent` is kept in the
    history and never acts. Events are ordered by time, author and counter. The `kind` an item was created with stays; a
    `resolve` or `drop` never closes a kind the owner closes (OWNER_CLOSED)."""
    items, early, early_resolutions = {}, [], []
    for event in sorted((e for e in events if isinstance(e, dict)), key=lambda e: (num(e.get('ts')), str(e.get('author', '')),
                                                                                    num(e.get('counter')), str(e.get('event_id', '')))):
        kind, ident, payload = event.get('event'), event.get('id'), event.get('payload')
        if kind not in EVENTS or not isinstance(ident, str) or not isinstance(payload, dict):
            continue
        state = items.get(ident)
        if state is None and kind == 'answer' and signers:
            early.append((ident, None, event))  # dated before its item by another clock
        if kind in ('resolve', 'drop') and 'revision' in payload and (state is None or payload['revision'] != state['revision']):
            early_resolutions.append(event)  # the reviewed revision may be dated after its resolution
            continue
        if kind == 'item':
            fields = read_fields(ident, payload)
            if state is None and fields is not None:
                items[ident] = {'id': ident, 'fields': fields, 'created': stamp(event.get('ts')), 'author': clean(event.get('author'), 40),
                                'revision': str(event.get('event_id', '')), 'verify': None, 'answer': None, 'closed': None,
                                'history': [brief(event)]}
            continue
        if state is None:
            continue
        state['history'].append(brief(event))
        if kind == 'update' and not state['closed']:
            fields = read_fields(ident, payload)
            if fields is not None and fields['kind'] == state['fields']['kind'] and fields != state['fields']:
                state['fields'], state['revision'], state['verify'] = fields, str(event.get('event_id', '')), None
        elif kind == 'verify' and payload.get('status') in VERIFY_STATUS and payload.get('revision') == state['revision']:
            state['verify'] = {'status': payload['status'], 'ts': stamp(event.get('ts')), 'note': clean(payload.get('note'), 300),
                               'evidence': clean(payload.get('evidence'), 300)}
        elif kind == 'answer' and not state['closed'] and signers:
            take_answer(state, event, signers)
            if not state['closed']:
                early.append((ident, state['revision'], event))
        elif kind in ('resolve', 'drop'):
            take_resolution(state, event)
    for ident, tried, event in early:
        state = items.get(ident)
        if state and not state['closed'] and state['revision'] != tried:
            take_answer(state, event, signers)
    for event in early_resolutions:
        state = items.get(event['id'])
        if state and event['payload']['revision'] == state['revision']:
            state['history'].append(brief(event))
            take_resolution(state, event)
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
    if state['answer']:
        lines.append("Answered with the owner's touch key (signature verified here):")
    if state['closed']:
        lines.append(f"Closed ({clean(state['closed']['outcome'], 20)}): {clean(state['closed']['note'], 300)}")
    lines.append('\nHistory:')
    for event in state['history']:
        lines.append(f"  {clean(iso(event.get('ts')), 32)} {clean(event.get('event'), 12)} by {clean(event.get('author'), 40)}")
    return '\n'.join(lines)


def nudge(items, now=None):
    """One line for a session's start: counts only, so no item text (any agent can write it) reaches every context."""
    counts = {}
    for state, _ in rank(items, now):
        counts[state['fields']['kind']] = counts.get(state['fields']['kind'], 0) + 1
    if not counts:
        return ''
    listed = ', '.join(f'{n} {kind}' for kind, n in sorted(counts.items()))
    return f'agent-review: {sum(counts.values())} open for the owner ({listed}); `agent-review digest` lists them.'


# ---- verifier ------------------------------------------------------------------------------------------------------------------


class Deadline(BaseException):
    """The nudge's time is up; not an Exception, so nothing on the way swallows it."""


def _expire(*_):
    raise Deadline


def bounded_nudge(store, signers, now):
    """The nudge's line, or '' when it cannot be had within NUDGE_SECONDS or at all."""
    previous = signal.signal(signal.SIGALRM, _expire)
    signal.setitimer(signal.ITIMER_REAL, NUDGE_SECONDS)
    try:
        return nudge(fold((store or NotesStore(timeout=NUDGE_SECONDS)).read(), signers), now)
    except (Exception, Deadline):  # noqa: BLE001
        return ''
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def pr_state(repo, number):
    """(state, head sha) of a pull request, or None when gh cannot say."""
    try:
        done = subprocess.run(['gh', 'pr', 'view', number, '--repo', repo, '--json', 'state,headRefOid'], capture_output=True,
                              text=True, timeout=60)
        said = json.loads(done.stdout) if not done.returncode else None
        return (str(said['state']), str(said['headRefOid']))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None


def check_item(state, items, pr=pr_state):
    """(status, note) from live state, or None when nothing in the item can be checked. Only structured fields are used:
    item text is never run."""
    fields = state['fields']
    deps = fields.get('depends_on', [])
    waiting = [d for d in deps if d in items and not items[d]['closed']]
    if waiting:
        return 'not-ready', clean('waiting on ' + ', '.join(waiting), 300)
    unknown = [d for d in deps if d not in items]
    if unknown:
        return 'needs-info', clean('unknown dependencies: ' + ', '.join(unknown), 300)
    match = PIN.fullmatch(fields.get('pinned_to', ''))
    found = pr(match[1], match[2]) if match else None
    if not found:
        return None
    name, (status, head) = f'{match[1]}#{match[2]}', found
    if status != 'OPEN':
        return 'stale', clean(f'{name} is {status.lower()}', 300)
    if match[3] and not head.startswith(match[3]):
        return 'stale', clean(f'{name} has a new head, {head[:12]}', 300)
    return 'ok', f"{name} is open{' at the pinned head' if match[3] else ''}"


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


def cmd_answer(store, ident, option, note, key, signers, now, sign=ssh_sign):
    state = fold(store.read(), signers).get(ident)
    if not state:
        raise ReviewError(f'no item {ident}')
    if state['closed']:
        raise ReviewError(f'{ident} is already closed')
    options = state['fields']['options']
    if not 1 <= option <= len(options):
        raise ReviewError(f'--option: 1 to {len(options)}')
    if not signers.lines():
        raise ReviewError(f'no touch key is pinned in {signers.path}: set agent_swarm_allowed_signers and apply chunk agents')
    note = text_ok(note, 300, False, 'note') if note else ''
    at = int(now.timestamp())
    fields, revision = state['fields'], state['revision']
    # everything that is signed, as ASCII: what the summary above leaves out must not differ unseen
    print(show(state, now) + '\n\nEvery field you are signing:\n' + json.dumps(fields, indent=1, sort_keys=True)
          + f"\n\nRevision: {clean(revision, 64)}, time {at}"
          + f"\nTarget: {clean(fields.get('pinned_to'), 200) or 'none pinned'}"
          + f"\nAction: {clean(fields.get('action'), 1500, True) or 'none given'}"
          + f"\nSigning option {option}: {clean(options[option - 1]['what'], 200)}"
          + (f"\nNote: {clean(note, 300)}" if note else '') + '\nTouch the key.', file=sys.stderr)
    message = answer_message(ident, revision, fields, option, note, at)
    signature = sign(key, message)
    why = signers.refusal(message, signature)
    if why:
        raise ReviewError(f'the signature is not accepted, nothing was written: {why}')
    store.append(ident, 'answer', {'option': option, 'note': note, 'at': at, 'signature': signature})
    events = store.read()
    after = fold(events, signers).get(ident)
    if after and after.get('signature') == signature:  # this answer closed it, not another one
        return f'answered {ident} with option {option}'
    if any(e.get('event') == 'answer' and e.get('id') == ident and (e.get('payload') or {}).get('signature') == signature
           for e in events if isinstance(e, dict) and isinstance(e.get('payload'), dict)):
        raise ReviewError(f'{ident} changed while you were signing, so the answer does not count: read it and answer again')
    return f'wrote the answer to {ident}, but the store does not show it yet: check with `agent-review show {ident}`'


def cmd_verify(store, idents, signers, now, pr=pr_state):
    """Write a `verify` event per checkable open item, when what it says is new or a day old."""
    items = fold(store.read(), signers)
    unknown = [i for i in idents if i not in items or items[i]['closed']]
    if unknown:
        raise ReviewError('no open item ' + ', '.join(clean(i, 64) for i in unknown))
    lines = []
    for state, _ in rank(items, now):
        if idents and state['id'] not in idents:
            continue
        result = check_item(state, items, pr)
        last = state['verify']
        pin = state['fields'].get('pinned_to', '')
        if not result and last and last['status'] == 'not-ready':
            # its dependency resolved: the old not-ready must not stay the latest event. A set pin that cannot be read is
            # not vouched for
            result = ('needs-info', 'pinned_to is not owner/repo#N[@sha]') if pin and not PIN.fullmatch(pin) \
                else None if pin else ('ok', 'dependencies resolved')
        if not result:
            lines.append(f"{state['id']}: nothing to check")
            continue
        status, note = result
        when = parse_ts(last['ts']) if last else None
        if not when or (last['status'], last['note']) != (status, note) or (now - when).days >= 1:
            store.append(state['id'], 'verify', {'status': status, 'note': note, 'revision': state['revision']})
        lines.append(f"{state['id']}: {status} ({note})")
    return '\n'.join(lines) or 'Nothing waits for review.'


def cmd_add(store, raw, signers=None):
    try:
        payload = json.loads(raw)
    except ValueError:
        raise ReviewError('add: input is not JSON') from None
    item = validate(payload)
    items = fold(store.read(), signers)
    existing = items.get(item['id'])
    if existing and existing['closed']:
        raise ReviewError(f"{item['id']} is closed ({clean(existing['closed']['outcome'], 20)}): use a new id, with the changed state in pinned_to")
    if existing and item['kind'] != existing['fields']['kind']:
        raise ReviewError(f"{item['id']} is a {existing['fields']['kind']}: its kind cannot change, use a new id")
    clash = same_title(items, item, item['id'])
    if clash:
        raise ReviewError(f'same title as open item {clash}: update that one (use its id)')
    title = norm_title(item['title'])
    for state in items.values():
        closed, fields = state['closed'], state['fields']
        if (closed and closed['outcome'] == 'declined' and title and norm_title(fields['title']) == title
                and fields.get('pinned_to') == item.get('pinned_to')):
            raise ReviewError(f"declined before as {state['id']}: change pinned_to if the situation changed")
    if existing:
        store.append(item['id'], 'update', item)
        return f"updated {item['id']}", []
    store.append(item['id'], 'item', item)
    count = len(open_items(items)) + 1
    warnings = []
    if count >= HARD_OPEN:
        warnings.append(f'{count} items open, over the cap of {HARD_OPEN}: it landed, resolve or merge items now')
    elif count > WARN_OPEN:
        warnings.append(f'{count} items open, over {WARN_OPEN}: resolve or merge some')
    return f"added {item['id']}", warnings


def cmd_resolve(store, ident, outcome, note, signers=None):
    items = fold(store.read(), signers)
    state = items.get(ident)
    if not state:
        raise ReviewError(f'no item {ident}')
    if state['closed']:
        raise ReviewError(f'{ident} is already closed')
    if state['fields'].get('kind') in OWNER_CLOSED:
        raise ReviewError(f"{ident} is a {state['fields']['kind']}: only a signed owner answer or a checked state change closes it")
    event_id = store.append(ident, 'resolve', {'outcome': outcome, 'note': text_ok(note, 300, False, 'note'),
                                                'revision': state['revision']})
    after = fold(store.read(), signers).get(ident)
    if not after or not after['closed'] or after.get('closed_by') != event_id:
        raise ReviewError(f'{ident} changed while resolving or the resolution is not visible: read it and check again')
    return f'resolved {ident} ({outcome})'


def main(argv=None, store=None, stdin=None, signers=None):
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
    answer = sub.add_parser('answer')
    answer.add_argument('id')
    answer.add_argument('--option', type=int, required=True)
    answer.add_argument('--key', required=True, help='the touch key file, such as ~/.ssh/id_ed25519_sk')
    answer.add_argument('--note', default='')
    sub.add_parser('verify').add_argument('id', nargs='*')
    sub.add_parser('nudge')
    args = parser.parse_args(argv)
    signers = signers or Signers()
    now = datetime.datetime.now(datetime.timezone.utc)
    if args.command == 'nudge':  # a session's start: short, and never an error
        text = bounded_nudge(store, signers, now)
        if text:
            print(text)
        return 0
    store = store or NotesStore()
    try:
        if args.command == 'add':
            try:
                raw = open(args.file).read() if args.file else (stdin or sys.stdin).read()
            except (OSError, UnicodeError) as exc:
                raise ReviewError(f'add: cannot read the input: {type(exc).__name__}') from None
            message, warnings = cmd_add(store, raw, signers)
            print(message)
            for warning in warnings:
                print(f'agent-review: {warning}', file=sys.stderr)
        elif args.command == 'resolve':
            print(cmd_resolve(store, args.id, args.outcome, args.note, signers))
        elif args.command == 'answer':
            print(cmd_answer(store, args.id, args.option, args.note, os.path.expanduser(args.key), signers, now))
        elif args.command == 'verify':
            print(cmd_verify(store, args.id, signers, now))
        elif args.command == 'digest':
            print(digest(fold(store.read(), signers), now))
        elif args.command == 'list':
            items = fold(store.read(), signers)
            if args.json:
                states = [s for s, _ in rank(items, now)] + ([s for s in items.values() if s['closed']] if args.all else [])
                print(json.dumps([{'id': s['id'], 'fields': s['fields'], 'trust': trust(s, now), 'answer': s['answer'],
                                   'closed': s['closed']} for s in states], indent=1, allow_nan=False))
            else:
                ranked = rank(items, now)
                print('\n'.join(line(s, w, now) for s, w in ranked) or 'Nothing waits for review.')
                if args.all:
                    for state in items.values():
                        if state['closed']:
                            print(f"closed: {clean(state['id'], 64)} ({clean(state['closed']['outcome'], 20)})")
        elif args.command == 'show':
            state = fold(store.read(), signers).get(args.id)
            if not state:
                raise ReviewError(f'no item {args.id}')
            print(json.dumps(state, indent=1, allow_nan=False) if args.json else show(state, now))
    except ReviewError as exc:
        print(f'agent-review: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
