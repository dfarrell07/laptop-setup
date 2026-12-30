#!/usr/bin/env python3
"""Gather what the macOS desktop widgets show into one JSON file that Widgets.swift draws.

Usage: collect.py CONFIG.json OUT.json. CONFIG: {"location": {"name", "lat", "lon"}, "tide_station": "1234567",
"clocks": [{"label", "timezone"}]}; an empty location or station leaves its card out. OUT: {"clocks": [...],
"cards": [{"title", "rows": [{"text", "color"?, "used"?, "target"?}]}]}. Network answers are cached beside OUT and a
source that fails keeps its last answer, marked with its age. "generated" is when it was written: the viewer says so
when that is old. A card that fails says so and leaves the others.
"""
import datetime as dt
import importlib.util
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request

AGENT = 'desktop-widgets (generic client)'
WEATHER = {0: 'Clear', 1: 'Mostly clear', 2: 'Partly cloudy', 3: 'Overcast', 45: 'Fog', 48: 'Fog', 51: 'Drizzle',
           53: 'Drizzle', 55: 'Drizzle', 56: 'Freezing drizzle', 57: 'Freezing drizzle', 61: 'Light rain', 63: 'Rain',
           65: 'Heavy rain', 66: 'Freezing rain', 67: 'Freezing rain', 71: 'Light snow', 73: 'Snow', 75: 'Heavy snow',
           77: 'Snow', 80: 'Showers', 81: 'Showers', 82: 'Heavy showers', 85: 'Snow showers', 86: 'Snow showers',
           95: 'Thunderstorm', 96: 'Thunderstorm, hail', 99: 'Thunderstorm, hail'}
STANDING = re.compile(r'^[ \t]*(?:[-*] )?Standing:[ \t]*(\S.*)')  # as agent-handoff reads it


def row(text, color=None, **extra):
    return {'text': text, **({'color': color} if color else {}), **extra}


def fetch(url):
    request = urllib.request.Request(url, headers={'User-Agent': AGENT, 'Accept': 'application/json'})
    with urllib.request.urlopen(request, timeout=10) as answer:
        return json.loads(answer.read(2_000_000))  # these answers are a few kB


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
    if saved and time.time() - saved['at'] < max_age:
        return saved['data'], time.time() - saved['at']
    try:
        data = get(url)
        if not valid(data):
            raise ValueError(f'{name}: not the answer asked for')
    except (OSError, ValueError, http.client.HTTPException):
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
    return [row(f'last update {int(age // 3600)} h ago' if age >= 3600 else f'last update {int(age // 60)} min ago',
                'dim')] if age > limit else []


def alerts_card(cache, place):
    url = f"https://api.weather.gov/alerts/active?point={place['lat']:.4f},{place['lon']:.4f}"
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
            end = dt.datetime.fromisoformat(until.replace('Z', '+00:00'))
            if end.timestamp() <= time.time():  # over, in an answer kept through an outage
                continue
            suffix = f' until {end.astimezone():%a %H:%M}'
        rows.append(row(f"{info.get('event', 'Alert')}{suffix}", color))
    rows += stale(age, 900)
    # nothing to say: no card
    return {'title': 'Alerts', 'rows': rows} if rows else None


def weather_card(cache, place):
    query = urllib.parse.urlencode({
        'latitude': place['lat'], 'longitude': place['lon'], 'timezone': 'auto', 'forecast_days': 5,
        'temperature_unit': 'fahrenheit', 'wind_speed_unit': 'mph',
        'current': 'temperature_2m,apparent_temperature,weather_code,wind_speed_10m',
        'daily': 'weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max'})
    data, age = cached(cache, 'weather', f'https://api.open-meteo.com/v1/forecast?{query}', 900, has('current', dict))
    title = place.get('name') or 'Weather'
    try:
        now, days = data['current'], data['daily']
        rows = [row(f"{now['temperature_2m']:.0f}° {WEATHER.get(now['weather_code'], '')}", 'big'),
                row(f"feels {now['apparent_temperature']:.0f}°, wind {now['wind_speed_10m']:.0f} mph", 'dim')]
        for i, day in enumerate(days['time']):
            rain = days['precipitation_probability_max'][i]
            rows.append(row(f"{dt.date.fromisoformat(day):%a}  {days['temperature_2m_max'][i]:.0f}° / "
                            f"{days['temperature_2m_min'][i]:.0f}°  {WEATHER.get(days['weather_code'][i], '')}"
                            f"{f'  {rain}%' if rain else ''}"))
    except (KeyError, TypeError, IndexError, ValueError):
        return {'title': title, 'rows': [row('no weather answer', 'warn')]}
    return {'title': title, 'rows': rows + stale(age, 3600)}


def tides_card(cache, station, now=None, get=fetch):
    now = now or dt.datetime.now().astimezone()
    query = urllib.parse.urlencode({
        'station': station, 'product': 'predictions', 'datum': 'MLLW', 'interval': 'hilo', 'units': 'english',
        'time_zone': 'gmt', 'format': 'json', 'begin_date': f'{now.astimezone(dt.timezone.utc):%Y%m%d}', 'range': 48})
    data, age = cached(cache, 'tides', f'https://api.tidesandcurrents.noaa.gov/api/prod/datagetter?{query}', 6 * 3600,
                     has('predictions', list), get, key=station)  # yesterday's answer still holds today's tides
    rows = []
    try:
        for tide in data['predictions']:
            when = dt.datetime.strptime(tide['t'], '%Y-%m-%d %H:%M').replace(tzinfo=dt.timezone.utc).astimezone()
            if when >= now and len(rows) < 4:
                kind = 'High' if tide['type'] == 'H' else 'Low '
                rows.append(row(f"{kind}  {when:%a %H:%M}  {float(tide['v']):.1f} ft"))
    except (KeyError, TypeError, ValueError):
        rows = []
    # a refresh is due every six hours: older than that by an hour is an outage
    return {'title': 'Tides', 'rows': rows + stale(age, 7 * 3600) if rows else [row('no tide answer', 'warn')]}


def left(seconds):
    if seconds >= 36 * 3600:
        return f'{seconds / 86400:.0f}d'
    return f'{seconds / 3600:.0f}h' if seconds >= 3600 else f'{max(seconds, 0) / 60:.0f}m'


def load_reading(path=Path(__file__).with_name('tokens.py')):
    """The bar's reading of a tk account (files/bar-tokens.py, installed beside this as tokens.py)."""
    spec = importlib.util.spec_from_file_location('tokens', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.reading


def tokens_card(report, now=None, reading=None):
    """One meter per subscription, the idle ones too: how much of its window is used against where an even spend would
    be. Behind that target is quota about to lapse."""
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
        used = 1 - pool['left'] / 100
        target = min(max(1 - reset / window, 0), 1) if window else None
        color = None
        # what lapses is the longest window's quota, so its reset sets how urgent that is, whichever figure is shown
        if quota['behind'] or quota['unstarted']:
            color = 'bad' if quota['reset'] - now < 48 * 3600 else 'warn'
        elif pool['left'] <= 0:
            color = 'dim'
        longer = (f", week or more {quota['long_left']:.0f}%, resets {left(quota['reset'] - now)}"
                  if quota['short'] and quota['reset'] > now else '')
        age = ' (old reading)' if quota['stale'] else ''
        rows.append(row(f"{name}  {pool['left']:.0f}% left, resets {left(reset)}{longer}{age}", color, used=round(used, 3),
                        **({'target': round(target, 3)} if target is not None else {})))
    rows += [row(f"{entry.get('target', '?')}  logged out", 'warn') for entry in report.get('unauthenticated') or []]
    return {'title': 'Tokens', 'rows': rows or [row('no subscriptions', 'dim')]}


def todo_card(report, limit=6):
    if report is None:
        return {'title': 'Waiting on you', 'rows': [row('todo-here gave no answer', 'warn')]}
    items = report.get('items', [])
    rows = [row(f"{'/'.join(i.get('needs', []))}: {i.get('what', i.get('id', ''))}") for i in items[:limit]]
    if len(items) > limit:
        rows.append(row(f'and {len(items) - limit} more', 'dim'))
    return {'title': f'Waiting on you ({len(items)})', 'rows': rows or [row('nothing', 'good')]}


def agents_card(handoffs, now=None, limit=8):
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
        name = path.stem[len('named-'):].rsplit('-', 1)[0].replace('_', ' ')
        doing = next((m[1].strip() for m in map(STANDING.match, lines) if m), None)
        found.append((age, row(f"{name} ({left(age)} ago): {doing or 'nothing standing'}", None if doing else 'dim')))
    rows = [r for _, r in sorted(found, key=lambda pair: pair[0])[:limit]]
    return {'title': 'Agents', 'rows': rows or [row('no recent sessions', 'dim')]}


def guarded(title, card, *args):
    """One card's surprise (an answer of an unexpected shape) is that card's alone."""
    try:
        return card(*args)
    except Exception as error:  # whatever it is, the other cards still show
        print(f'{title}: {error!r}', file=sys.stderr)
        return {'title': title, 'rows': [row('failed: see the log', 'warn')]}


def amount(count):
    """As the bar's totals write it: tenths under 10, truncated, G from 1024M."""
    tenths, unit = count * 10 // 2**20, 'M'
    if tenths >= 10240:
        tenths, unit = count * 10 // 2**30, 'G'
    return f'{tenths // 10}.{tenths % 10}{unit}' if tenths < 100 else f'{tenths // 10}{unit}'


def net_card(samples, now=None):
    """What the default interface moved in the last 1, 5 and 15 minutes, from the bar's samples ("ms iface rx tx"), by
    the bar's rules. The bar has no room to show these beside everything else."""
    now = (now or time.time()) * 1000
    try:
        text = samples.read_text(errors='replace')
    except OSError:
        return None
    lines = []
    for words in (line.split() for line in text.splitlines()):
        if len(words) == 4 and all(word.isascii() and word.isdigit() for word in (words[0], *words[2:])):
            lines.append((int(words[0]), words[1], int(words[2]), int(words[3])))
    lines = [line for line in lines if line[0] <= now]  # the clock was set back: as the bar, none from the future
    if not lines or now - lines[-1][0] > 120000:  # no bar, or no network: no card
        return None
    at, iface, rx, tx = lines[-1]
    kept = []
    for line in (line for line in lines if line[1] == iface):
        if kept and (line[2] < kept[-1][2] or line[3] < kept[-1][3]):  # the counters restarted: nothing before counts
            kept = []
        kept.append(line)
    rows = []
    for minutes in (1, 5, 15):
        start = at - minutes * 60000
        # the last sample from at most 30 s before the window's start
        old = [line for line in kept if start - 30000 <= line[0] <= start]
        moved = f'down {amount(rx - old[-1][2])}, up {amount(tx - old[-1][3])}' if old else 'not yet known'
        rows.append(row(f'{minutes} min:  {moved}'))
    return {'title': 'Network', 'rows': rows}


def collect(config, cache, home):
    place = config.get('location') or {}
    cards = []
    if place.get('lat') is not None and place.get('lon') is not None:
        place = {**place, 'lat': float(place['lat']), 'lon': float(place['lon'])}
        cards += [guarded('Alerts', alerts_card, cache, place), guarded('Weather', weather_card, cache, place)]
    if config.get('tide_station'):
        cards.append(guarded('Tides', tides_card, cache, str(config['tide_station'])))
    cards.append(guarded('Network', net_card, home / '.cache/sketchybar/netsum'))
    local = home / '.local/bin'
    cards.append(guarded('Tokens', tokens_card, run_json([str(local / 'delegate'), 'tokens', '--json'])))
    cards.append(guarded('Waiting on you', todo_card, run_json([str(local / 'todo-here'), 'list', '--json'])))
    cards.append(guarded('Agents', agents_card, home / '.local/state/agent-handoff'))
    return {'generated': time.time(), 'clocks': config.get('clocks') or [], 'cards': [c for c in cards if c]}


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
