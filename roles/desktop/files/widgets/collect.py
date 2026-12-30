#!/usr/bin/env python3
"""Gather what the macOS desktop widgets show into one JSON file that Widgets.swift draws.

Usage: collect.py CONFIG.json OUT.json. CONFIG: {"location": {"name", "lat", "lon"}, "tide_station": "1234567",
"clocks": [{"label", "timezone"}]}; an empty location or station leaves its card out. OUT: {"clocks": [...],
"cards": [{"title", "detail"?, "rows": [{"text", "detail"?, "color"?, "icon"?, "left"?, "target"?, "range"?, "chart"?,
"name"?, "lead"?, "gap"?, "hidden"?}], "wide"?}]}; icon is an SF Symbol, range a day's temperatures on the scale of all
days, chart a curve (see chart()). A row with a name is a list's: lead, name and text in columns, gap points below the
one above, and hidden says how many a "+N more" row stands for.
Network answers are cached beside OUT and a source that fails keeps its last answer, marked with its age. "generated" is
when it was written: the viewer says so when that is old. A card that fails says so and leaves the others.
"""
import datetime as dt
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.parse

AGENT = 'desktop-widgets (generic client)'
WEATHER = {0: 'Clear', 1: 'Mostly clear', 2: 'Partly cloudy', 3: 'Overcast', 45: 'Fog', 48: 'Fog', 51: 'Drizzle',
           53: 'Drizzle', 55: 'Drizzle', 56: 'Freezing drizzle', 57: 'Freezing drizzle', 61: 'Light rain', 63: 'Rain',
           65: 'Heavy rain', 66: 'Freezing rain', 67: 'Freezing rain', 71: 'Light snow', 73: 'Snow', 75: 'Heavy snow',
           77: 'Snow', 80: 'Showers', 81: 'Showers', 82: 'Heavy showers', 85: 'Snow showers', 86: 'Snow showers',
           95: 'Thunderstorm', 96: 'Thunderstorm, hail', 99: 'Thunderstorm, hail'}
# SF Symbols for the codes above, by day and by night
ICONS = {0: ('sun.max.fill', 'moon.stars.fill'), 1: ('sun.max.fill', 'moon.stars.fill'),
         2: ('cloud.sun.fill', 'cloud.moon.fill'), 3: ('cloud.fill',) * 2,
         **dict.fromkeys((45, 48), ('cloud.fog.fill',) * 2), **dict.fromkeys((51, 53, 55), ('cloud.drizzle.fill',) * 2),
         **dict.fromkeys((56, 57, 66, 67), ('cloud.sleet.fill',) * 2),
         **dict.fromkeys((61, 63), ('cloud.rain.fill',) * 2), **dict.fromkeys((65, 82), ('cloud.heavyrain.fill',) * 2),
         **dict.fromkeys((71, 73, 75, 77, 85, 86), ('cloud.snow.fill',) * 2),
         **dict.fromkeys((80, 81), ('cloud.sun.rain.fill', 'cloud.moon.rain.fill')),
         **dict.fromkeys((95, 96, 99), ('cloud.bolt.rain.fill',) * 2)}
STANDING = re.compile(r'^[ \t]*(?:[-*] )?Standing:[ \t]*(\S.*)')  # as agent-handoff reads it
# what a step needs from the owner, the first match naming its group; anything else is "in person"
NEEDS = (('root', 'root password', 'lock.fill'), ('touch|yubikey', 'YubiKey', 'key.fill'),
         ('browser|sso|login', 'browser', 'globe'), ('review', 'review', 'arrow.triangle.pull'),
         ('', 'in person', 'hand.raised.fill'))
EACH = 5  # steps shown per group


def row(text, color=None, **extra):
    return {'text': text, **({'color': color} if color else {}), **extra}


def number(value, digits=0):
    """A finite number: one NaN would make the whole file unreadable to Swift. Never -0."""
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(value)
    return round(value, digits) + 0.0


def icon(code, day=True):
    return ICONS.get(code, ('cloud.fill',) * 2)[0 if day else 1]


def chart(kind, start, end, values, points, marks):
    """What a curve needs: its time span, the scale (the lowest and highest of values, which may cover more than this
    curve), its [time, value] points and the marked ones: {"at", "value", "text", "detail"?, "icon"?}."""
    return {'kind': kind, 'start': start, 'end': end, 'low': min(values), 'high': max(values), 'points': points,
            'marks': marks}


def fetch(url):
    return run_json(['/usr/bin/curl', '-q', '-fsSL', '--max-redirs', '3', '--proto-redir', '=https', '--max-time', '10', '--max-filesize', '2000000', '-A', AGENT,
                     '-H', 'Accept: application/json', url])  # these answers are a few kB


def cached(cache, name, url, max_age, valid, get=fetch, key=None):
    """The JSON at url, at most max_age seconds old; the last good answer when the fetch fails or answers something else:
    (data, age). valid(data) says which answers are good; key names what was asked when the url holds more than that."""
    path, key = cache / f'{name}.json', key or url
    try:
        saved = json.loads(path.read_text())
        if saved['key'] != key or not valid(saved['data']):
            saved = None
    except (OSError, ValueError, KeyError, TypeError):
        saved = None
    if saved and 0 <= time.time() - saved['at'] < max_age:  # from the future: the clock was set back
        return saved['data'], time.time() - saved['at']
    data = get(url)
    if not valid(data):
        return (saved['data'], time.time() - saved['at']) if saved else (None, 0)
    path.write_text(json.dumps({'key': key, 'at': time.time(), 'data': data}))
    return data, 0


def has(name, kind):
    return lambda data: isinstance(data, dict) and isinstance(data.get(name), kind)


def run_json(argv):
    try:
        # codex is npm's: without it on PATH, tk leaves its accounts out
        env = {**os.environ, 'PATH': f"{os.environ.get('PATH', '')}:{Path.home()}/.npm-global/bin"}
        done = subprocess.run(argv, capture_output=True, text=True, timeout=20, check=True, env=env)
        return json.loads(done.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def stale(age, limit):
    if age < 0:  # written before the clock was set back
        return [row('last update at an unknown time', 'dim')]
    return [row(f'last update {int(age // 3600)} h ago' if age >= 3600 else f'last update {int(age // 60)} min ago',
                'dim')] if age > limit else []


def alerts_card(cache, place):
    url = f"https://api.weather.gov/alerts/active?point={place['lat']},{place['lon']}"
    data, age = cached(cache, 'alerts', url, 300, has('features', list))
    if data is None:
        return {'title': 'Alerts', 'rows': [row('no answer from weather.gov', 'warn')]}
    rows = []
    for feature in data['features']:
        info = feature.get('properties') or {}
        color = 'bad' if info.get('severity') in ('Extreme', 'Severe') else 'warn'
        until = info.get('ends') or info.get('expires')
        suffix = ''
        if until:
            try:
                end = dt.datetime.fromisoformat(until.replace('Z', '+00:00'))
                if end.timestamp() <= time.time():  # over, in an answer kept through an outage
                    continue
                suffix = f' until {end.astimezone():%a %H:%M}'
            except (AttributeError, TypeError, ValueError, OverflowError):
                pass  # a date that cannot be read: the alert without it
        rows.append(row(f"{info.get('event', 'Alert')}{suffix}", color))
    rows += stale(age, 900)
    # nothing to say: no card
    return {'title': 'Alerts', 'rows': rows} if rows else None


def hours_row(hours, now):
    """The temperature over the next 24 hours, marked every three; nothing when the answer lacks them."""
    try:
        start = now // 3600 * 3600
        found = [(at, number(hours['temperature_2m'][i], 1), icon(hours['weather_code'][i], hours['is_day'][i]))
                 for i, at in enumerate(hours['time']) if start <= at <= start + 86400]
        marks = [{'at': at, 'value': value, 'text': f'{number(value):.0f}°', 'detail': f'{when:%H}', 'icon': name}
                 for at, value, name in found for when in [dt.datetime.fromtimestamp(at)] if when.hour % 3 == 0]
        return [row('', chart=chart('heat', start, start + 86400, [value for _, value, _ in found],
                                    [[at, value] for at, value, _ in found], marks))]
    except (KeyError, TypeError, IndexError, ValueError):
        return []


def weather_card(cache, place, now=None, get=fetch):
    now = now or time.time()
    query = urllib.parse.urlencode({
        'latitude': place['lat'], 'longitude': place['lon'], 'timezone': 'auto', 'forecast_days': 5,
        'temperature_unit': 'fahrenheit', 'wind_speed_unit': 'mph', 'timeformat': 'unixtime',
        'current': 'temperature_2m,apparent_temperature,weather_code,wind_speed_10m,is_day',
        'hourly': 'temperature_2m,weather_code,is_day',
        'daily': 'weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max'})
    data, age = cached(cache, 'weather', f'https://api.open-meteo.com/v1/forecast?{query}', 900, has('current', dict),
                       get)
    title = place.get('name') or 'Weather'
    try:
        current, days = data['current'], data['daily']
        rows = [row(f"{number(current['temperature_2m']):.0f}° {WEATHER.get(current['weather_code'], '')}", 'big',
                    detail=f"feels {number(current['apparent_temperature']):.0f}°, "
                           f"wind {number(current['wind_speed_10m']):.0f} mph",
                    icon=icon(current['weather_code'], current['is_day']))]
        rows += hours_row(data.get('hourly'), now)
        lows, highs = ([number(v) for v in days[f'temperature_2m_{end}']] for end in ('min', 'max'))
        for i, day in enumerate(days['time']):
            if day + 86400 <= now:  # over, in an answer kept through an outage
                continue
            rain = days['precipitation_probability_max'][i]
            # midnight there, as if it were UTC (open-meteo's rule for unixtime days)
            date = dt.datetime.fromtimestamp(day + data['utc_offset_seconds'], dt.timezone.utc)
            rows.append(row(f'{date:%a}', detail=f'{rain}%' if rain else '', icon=icon(days['weather_code'][i]),
                            range={'low': lows[i], 'high': highs[i], 'min': min(lows), 'max': max(highs)}))
    except (KeyError, TypeError, IndexError, ValueError):
        return {'title': title, 'rows': [row('no weather answer', 'warn')]}
    return {'title': title, 'rows': rows + stale(age, 3600)}


def tide_heights(cache, station, now, interval, get):
    """NOAA's predictions from yesterday on, as (time, feet), and their age. Five days, so that an
    answer kept for hours, or through an outage, still covers today and tomorrow in any time zone."""
    first = now.astimezone(dt.timezone.utc) - dt.timedelta(days=1)
    query = urllib.parse.urlencode({
        'station': station, 'product': 'predictions', 'datum': 'MLLW', 'interval': interval, 'units': 'english',
        'time_zone': 'gmt', 'format': 'json', 'begin_date': f'{first:%Y%m%d}', 'range': 120})

    def valid(data):  # a station with only highs and lows says so for the curve: kept, not asked again every minute
        return has('predictions', list)(data) or interval != 'hilo' and 'No Predictions data' in str(data)
    data, age = cached(cache, f'tides-{interval}', f'https://api.tidesandcurrents.noaa.gov/api/prod/datagetter?{query}',
                       6 * 3600, valid, get, key=station)
    try:
        return [(dt.datetime.strptime(p['t'], '%Y-%m-%d %H:%M').replace(tzinfo=dt.timezone.utc).timestamp(),
                 number(p['v'], 2)) for p in data['predictions']], age
    except (KeyError, TypeError, ValueError):
        return [], age


def tides_card(cache, station, now=None, get=fetch):
    """The sea today and tomorrow, a day to a curve, on one scale. Without a curve from NOAA only the highs and lows."""
    now = now or dt.datetime.now().astimezone()
    extremes, age = tide_heights(cache, station, now, 'hilo', get)
    curve, curve_age = tide_heights(cache, station, now, '30', get)
    today = now.astimezone().date()
    midnights = [dt.datetime.combine(today + dt.timedelta(days=n), dt.time()).timestamp() for n in range(3)]
    shown = [feet for at, feet in extremes + curve if midnights[0] <= at <= midnights[2]]
    rows = []
    for start, end in zip(midnights, midnights[1:]):
        points = [[at, feet] for at, feet in curve if start <= at <= end]
        marks = [{'at': at, 'value': feet, 'text': f'{number(feet, 1):.1f} ft',
                  'detail': f'{dt.datetime.fromtimestamp(at):%H:%M}'} for at, feet in extremes if start <= at < end]
        if points or marks:
            rows.append(row(f'{dt.datetime.fromtimestamp(start):%a} {dt.datetime.fromtimestamp(start).day}',
                            detail=level(points, now.timestamp()),
                            chart=chart('sea', start, end, shown, points, marks)))
    # a refresh is due every six hours: older than that by an hour is an outage
    return {'title': 'Tides', 'rows': rows + stale(max(age, curve_age), 7 * 3600) if rows
            else [row('no tide answer', 'warn')]}


def level(points, now):
    """How high the sea is now and where it is going, between the two points around now."""
    for (at, feet), (later, then) in zip(points, points[1:]):
        if at <= now < later:
            height = number(feet + (then - feet) * (now - at) / (later - at), 1)
            return f"now {height:.1f} ft, {'rising' if then > feet else 'falling'}"
    return ''


def left(seconds):
    """Time left, rounded down."""
    seconds = max(int(seconds), 0)
    if seconds >= 36 * 3600:
        return f'{seconds // 86400}d'
    return f'{seconds // 3600}h' if seconds >= 3600 else f'{seconds // 60}m'


def load_reading(path=Path(__file__).with_name('tokens.py')):
    """The reading of a tk account (files/bar-tokens.py, installed beside this as tokens.py)."""
    spec = importlib.util.spec_from_file_location('tokens', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.reading


def tokens_card(report, now=None, reading=None):
    """One meter per subscription, the idle ones too: how much of its quota is left against what an even spend would
    leave. Past that tick is quota about to lapse."""
    if not report:
        return {'title': 'Tokens', 'rows': [row('tk gave no answer', 'warn')]}
    reading = reading or load_reading()
    now = now or time.time()
    rows = []
    for account in report.get('accounts', []):
        name = account.get('target', '?')
        quota = reading(account, now)
        if quota is None:
            rows.append(row(f'{name}  ?', 'dim'))
            continue
        pool = quota['shown']
        window, reset = pool.get('window') or 0, pool['reset'] - now
        target = min(max(reset / window, 0), 1) if window else None
        color = None
        # what lapses is the longest window's quota, so its reset sets how urgent that is, whichever figure is shown
        if quota['behind'] or quota['unstarted']:
            color = 'bad' if quota['reset'] - now < 48 * 3600 else 'warn'
        elif pool['left'] <= 0:
            color = 'dim'
        longer = (f"{quota['long_name']} {quota['long_left']:.0f}% {left(quota['reset'] - now)}  ·  "
                  if quota['short'] and 'long_left' in quota else '')
        old = ' (old)' if quota['stale'] else ''
        rows.append(row(name, color, detail=f"{longer}{pool['left']:.0f}% left{old}, {left(reset)}",
                        left=round(pool['left'] / 100, 3), **({'target': round(target, 3)} if target is not None else {})))
    rows += [row(f"{entry.get('target', '?')}  logged out", 'warn') for entry in report.get('unauthenticated') or []]
    return {'title': 'Tokens', 'rows': rows or [row('no subscriptions', 'dim')]}


def brief(text):
    """The first clause of a note written for a full page: no asides in brackets, nothing after a full stop or semicolon."""
    text = re.sub(r'\s*\([^()]*(?:\)|$)', '', text)
    text = re.split(r'[;.](?:\s|$)', text.strip(), maxsplit=1)[0]
    comma = text.rfind(', ', 35, 66) if len(text) > 66 else -1
    return text[:comma] if comma > 0 else text


def todo_card(cache, now=None):
    """What is waiting on the owner, by what each step needs of them, from the two files owner-todo writes: owner-count
    ("N <epoch> U", U: checks that could not tell) and owner-steps (name, needs, command and what it is,
    tab-separated)."""
    title = 'Waiting on you'
    try:
        count, at, unknown = map(int, (cache / 'owner-count').read_text().split()[:3])
    except (OSError, ValueError):
        return {'title': title, 'wide': True, 'rows': [row('no count yet: make owner-todo', 'warn')]}
    try:
        lines = (cache / 'owner-steps').read_text(errors='replace').split('\n')
    except OSError:
        lines = []
    found = {}
    for name, needs, _, what in (f for f in (line.split('\t') for line in lines) if len(f) == 4):
        name, note = re.sub(r' \[.*\]$', '', name), brief(what)  # without who queued it
        if name in found:  # listed and queued: once, with the note that says more
            count -= 1
            if len(note) <= len(found[name][1]):
                continue
        found[name] = needs, note
    groups = {label: [] for _, label, _ in NEEDS}
    for name, (needs, note) in found.items():
        label = next(label for words, label, _ in NEEDS if re.search(words, needs, re.I))
        groups[label].append(row(note, 'dim' if note.startswith('NOT READY') else None, name=name))
    rows = []
    for _, label, symbol in NEEDS:
        steps = sorted(groups[label], key=lambda r: 'color' in r)  # not ready last, else in the order to run them
        if not steps:
            continue
        steps[0].update(lead=label, icon=symbol, gap=10 if rows else 4)
        rows += steps[:EACH]
        if len(steps) > EACH:
            rows.append(row('', 'dim', name=f'+{len(steps) - EACH} more', hidden=len(steps) - EACH))
    if not rows:  # a count with no steps to show is not 'nothing', and neither is a check that could not tell
        rows = [row(f'{count} left: make owner-todo', 'warn') if count else
                row('nothing found, but not every check ran', 'dim') if unknown else row('nothing', 'good')]
    rows += stale((now or time.time()) - at, 6 * 3600)
    return {'title': f'{title}  {count}' if count else title, 'wide': True, 'rows': rows,
            **({'detail': f'{unknown} could not be checked'} if unknown else {})}


def agents_card(handoffs, now=None):
    """Named sessions with a handoff written in the last 12 hours, newest first, with what each says it is doing."""
    now = now or time.time()
    found = []
    for path in handoffs.glob('named-*.md'):
        try:
            age = now - path.stat().st_mtime
            done = path.with_suffix('.done')
            if age > 12 * 3600 or (done.exists() and done.stat().st_mtime >= path.stat().st_mtime):
                continue
            lines = path.read_text(errors='replace').splitlines()
        except OSError:
            continue
        name = path.stem[len('named-'):].rsplit('-', 1)[0].replace('_s_', "'s ").replace('_', ' ').strip()
        doing = next((m[1].strip() for m in map(STANDING.match, lines) if m), None)
        found.append((age, row(brief(doing) if doing else 'nothing standing', None if doing else 'dim', name=name,
                               lead=f'{left(age)} ago' if age >= 60 else 'now')))
    rows = [r for _, r in sorted(found, key=lambda pair: pair[0])]
    if not rows:
        return {'title': 'Agents', 'wide': True, 'rows': [row('no handoff in the last 12 h', 'dim')]}
    rows[0]['gap'] = 4
    return {'title': 'Agents', 'wide': True, 'rows': rows, 'detail': 'by last handoff'}


def guarded(title, card, *args):
    """One card's surprise (an answer of an unexpected shape) is that card's alone."""
    try:
        return card(*args)
    except Exception as error:  # whatever it is, the other cards still show
        print(f'{title}: {error!r}', file=sys.stderr)
        return {'title': title, 'rows': [row('failed: see the log', 'warn')]}


def clean(value):
    """One line of text Swift can read: one string it cannot (a lone surrogate, a number) would reject the whole file."""
    text = str(value).encode('utf-8', 'replace').decode()
    return re.sub(r'\s*[^\S ]\s*', ' ', text).strip()[:200]  # line breaks and tabs; spaces that align stay


def readable(board):
    board['clocks'] = [{k: clean(c.get(k) or '') for k in ('label', 'timezone')}
                       for c in board['clocks'] if isinstance(c, dict)]
    for card in board['cards']:
        card.update({k: clean(card[k]) for k in ('title', 'detail') if k in card})
        for line in card['rows']:
            for part in (line, *line.get('chart', {}).get('marks', [])):
                part.update({k: clean(part[k]) for k in ('text', 'detail', 'lead', 'name') if k in part})
    return board


def collect(config, cache, home):
    place = config.get('location') or {}
    cards = []
    if place.get('lat') is not None and place.get('lon') is not None:
        # about a kilometre is all a forecast needs, and all that leaves this machine
        place = {**place, 'lat': round(float(place['lat']), 2), 'lon': round(float(place['lon']), 2)}
        cards += [guarded('Alerts', alerts_card, cache, place), guarded('Weather', weather_card, cache, place)]
    if config.get('tide_station'):
        cards.append(guarded('Tides', tides_card, cache, str(config['tide_station'])))
    local = home / '.local/bin'
    cards.append(guarded('Tokens', tokens_card, run_json([str(local / 'delegate'), 'tokens', '--json'])))
    cards.append(guarded('Waiting on you', todo_card, home / '.cache/laptop-setup'))
    cards.append(guarded('Agents', agents_card, home / '.local/state/agent-handoff'))
    return readable({'generated': time.time(), 'clocks': config.get('clocks') or [], 'cards': [c for c in cards if c]})


def main(argv):
    config = json.loads(Path(argv[1]).read_text())
    out = Path(argv[2])
    cache = out.parent / 'cache'
    cache.mkdir(parents=True, exist_ok=True)
    result = collect(config, cache, Path.home())
    temp = out.with_name(f'{out.name}.{os.getpid()}')
    temp.write_text(json.dumps(result))
    temp.replace(out)


if __name__ == '__main__':
    main(sys.argv)
