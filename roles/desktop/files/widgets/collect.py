#!/usr/bin/env python3
"""Gather what the macOS desktop widgets show into one JSON file that Widgets.swift draws.

Usage: collect.py CONFIG.json OUT.json. CONFIG: {"location": {"name", "lat", "lon"}, "tide_station": "1234567",
"clocks": [{"label", "timezone"}], "beach_notes": [{"months": "11-4", "text", "icon"?}], "beach_faces": degrees,
"bar_height": points (Widgets.swift alone reads it), "calendar": true for the Calendar card (calendar.swift reads the
events)}; an empty location or station leaves its part out. OUT: {"clocks": [...], "cards": [{"title", "detail"?, "rows": [{"text",
"detail"?, "color"?, "icon"?, "left"?, "target"?, "range"?, "chart"?, "name"?, "lead"?, "gap"?, "hidden"?}], "wide"?,
"scene"?}]}; icon is an SF Symbol or one of LIFE, range a day's temperatures on the scale of all days, chart a curve (see
chart()), scene the picture of the beach (see beach_card()). A row with a name is a list's: lead, name and text in
columns, gap points below the one above, and hidden says how many a "+N more" row stands for.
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
COMPASS = ('N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW')
# the drawings Widgets.swift has for a beach note
LIFE = ('whale', 'dolphin', 'seal', 'shark', 'fish', 'jellyfish', 'turtle', 'crab', 'shell', 'bird', 'butterfly')
STANDING = re.compile(r'^[ \t]*(?:[-*] )?Standing:[ \t]*(\S.*)')  # as agent-handoff reads it
# what a step needs from the owner, the first match naming its group; anything else is "in person"
NEEDS = (('root', 'root password', 'lock.fill'), ('touch|yubikey', 'YubiKey', 'key.fill'),
         ('browser|sso|login', 'browser', 'globe'), ('review', 'review', 'arrow.triangle.pull'),
         ('', 'in person', 'hand.raised.fill'))
EACH = 3  # steps shown per group
NOTE = 48  # characters of a note: well inside half the column
PAIRS = {'(': ')', '[': ']', '{': '}', '"': '"', '`': '`', '“': '”', "'": "'"}
# a line that starts something else, so the one before it has not wrapped onto it
BLOCK = re.compile(r'\s*(?:$|#|\||```|[-*+] |\d+[.)] )|[A-Z][\w /-]{0,30}:(?:\s|$)')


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
    curve), its unbroken runs of [time, value] points and the marked ones: {"at", "value", "text", "detail"?, "icon"?,
    "above"?}."""
    return {'kind': kind, 'start': start, 'end': end, 'low': min(values), 'high': max(values), 'runs': points,
            'marks': marks}


def fetch(url):
    return run_json(['/usr/bin/curl', '-q', '-fsSL', '--max-redirs', '3', '--proto-redir', '=https', '--max-time', '10', '--max-filesize', '2000000', '-A', AGENT,
                     '-H', 'Accept: application/json', url])  # these answers are a few kB


def cached(cache, name, url, max_age, valid, get=fetch, key=None, weak=lambda data: False):
    """The JSON at url, at most max_age seconds old; the last good answer when the fetch fails or answers something else:
    (data, age). valid(data) says which answers are good, weak(data) which of them never replace a better one; key names
    what was asked when the url holds more than that."""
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
    if not valid(data) or saved and weak(data) and not weak(saved['data']):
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
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        # not the error's own text, which holds the arguments: the URL there has the location
        why = (f'exit {error.returncode}' if isinstance(error, subprocess.CalledProcessError)
               else getattr(error, 'strerror', None) or ('timed out' if isinstance(error, subprocess.TimeoutExpired)
                                                         else str(error)))
        # only curl's: another program's stderr may name accounts or tokens
        said = (getattr(error, 'stderr', None) or '') if Path(argv[0]).name == 'curl' else ''
        said = said.decode(errors='replace') if isinstance(said, bytes) else said
        said = re.sub(r'https?://\S+|[\w-]{32,}', '...', said, flags=re.I).strip()[-300:]  # nor an address or a token it repeats
        print(f'{Path(argv[0]).name}: {why}' + (f': {said}' if said else ''), file=sys.stderr)
        return None


def stale(age, limit):
    if age < 0:  # written before the clock was set back
        return [row('last update at an unknown time', 'dim')]
    return [row(f'last update {ago(age)}', 'dim')] if age > limit else []


def ago(age):
    return f'{int(age // 3600)} h ago' if age >= 3600 else f'{int(age // 60)} min ago'


def runs(points, step):
    """The points as unbroken stretches: no line is drawn across a gap in what the source gave."""
    found = []
    for point in points:
        if not found or point[0] - found[-1][-1][0] > step * 1.5:
            found.append([])
        found[-1].append(point)
    return found


def alert_rows(data):
    """What the US weather service warns of here."""
    rows, bad = [], 0
    for feature in data['features']:
        try:
            info = dict(feature.get('properties') or {})
        except (AttributeError, TypeError, ValueError) as error:
            print(f'alerts: {error!r}', file=sys.stderr)
            bad += 1
            continue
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
        rows.append(row(f"{info.get('event', 'Alert')}{suffix}", color, icon='exclamationmark.triangle.fill'))
    return rows + ([row('an alert cannot be read', 'warn')] if bad else [])


def forecast(cache, place, get=fetch):
    """Open-Meteo's weather here, now and for five days, and its age. Two cards read it."""
    query = urllib.parse.urlencode({
        'latitude': place['lat'], 'longitude': place['lon'], 'timezone': 'auto', 'forecast_days': 5,
        'temperature_unit': 'fahrenheit', 'wind_speed_unit': 'mph', 'timeformat': 'unixtime',
        'current': 'temperature_2m,apparent_temperature,weather_code,cloud_cover,wind_speed_10m,wind_direction_10m,'
                   'wind_gusts_10m',
        'hourly': 'temperature_2m,weather_code,is_day',
        'daily': 'weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max'})
    return cached(cache, 'weather', f'https://api.open-meteo.com/v1/forecast?{query}', 900, has('current', dict), get)


def hours_row(hours, now):
    """The temperature over the next 24 hours, marked every three; nothing when the answer lacks them."""
    start = now // 3600 * 3600
    points, marks = [], []
    for i, at in enumerate(hours['time']):
        try:
            if start <= at <= start + 86400:
                value, name = number(hours['temperature_2m'][i], 1), icon(hours['weather_code'][i], hours['is_day'][i])
                points.append([at, value])
                when = dt.datetime.fromtimestamp(at)
                if when.hour % 3 == 0:
                    marks.append({'at': at, 'value': value, 'text': f'{number(value):.0f}°', 'detail': f'{when:%H}',
                                  'icon': name})
        except (TypeError, IndexError, ValueError):
            continue  # an hour without a number is a gap, not the end of the curve
    return [row('', chart=chart('heat', start, start + 86400, [value for _, value in points], runs(points, 3600),
                                marks))] if points else []


def day_rows(data, now):
    """The coming days on one scale of temperatures."""
    days, found = data['daily'], []
    for i, day in enumerate(days['time']):
        try:
            low, high = (number(days[f'temperature_2m_{end}'][i]) for end in ('min', 'max'))
            # midnight there, as if it were UTC (open-meteo's rule for unixtime days)
            date = dt.datetime.fromtimestamp(day + data['utc_offset_seconds'], dt.timezone.utc)
            rain = days['precipitation_probability_max'][i]
            if day + 86400 > now:  # else over, in an answer kept through an outage
                found.append((low, high, f'{date:%a}', f'{rain}%' if rain and rain >= 10 else '', icon(days['weather_code'][i])))
        except (TypeError, IndexError, ValueError):
            continue  # a day without its numbers: the others still show
    return [row(name, detail=rain, icon=sky, range={'low': low, 'high': high, 'min': min(d[0] for d in found),
                                                    'max': max(d[1] for d in found)})
            for low, high, name, rain, sky in found]


def weather_card(data, age, now=None):
    """The days ahead; how it is now is the beach card's. A further kind of forecast is one more list of rows here."""
    now = now or time.time()
    rows = []
    for part in (lambda: hours_row(data['hourly'], now), lambda: day_rows(data, now)):
        try:
            rows += part()
        except (KeyError, TypeError, ValueError):
            pass  # that part alone
    # its age first, as on every card: a short screen cuts the last rows
    return {'title': 'Forecast', 'rows': stale(age, 3600) + rows if rows else [row('no weather answer', 'warn')]}


def air_now(data):
    """The sky and the wind of the picture, from Open-Meteo's current conditions."""
    current, scene = data['current'], {}
    try:
        code = current['weather_code']
        kind = ('storm' if code >= 95 else 'snow' if code in (71, 73, 75, 77, 85, 86) else 'fog' if code in (45, 48)
                else 'rain' if code >= 51 else '')
        scene['air'] = {'text': f"{number(current['temperature_2m']):.0f}°",
                        'detail': f"{WEATHER.get(code, '')}, feels {number(current['apparent_temperature']):.0f}°".lstrip(', '),
                        'cloud': min(max(number(current['cloud_cover']) / 100, 0), 1), 'kind': kind,
                        'heavy': code in (65, 75, 82, 95, 96, 99)}
    except (KeyError, TypeError, ValueError):
        pass
    try:
        speed, source = number(current['wind_speed_10m']), number(current['wind_direction_10m'])
        scene['wind'] = {'speed': speed, 'from': source,
                         'text': f"{speed:.0f} mph {COMPASS[int((source + 22.5) % 360 // 45)]}"}
        gust = number(current['wind_gusts_10m'])
        if gust >= speed + 10:
            scene['wind']['text'] += f', gusts {gust:.0f}'
    except (KeyError, TypeError, ValueError):
        pass
    return scene


def waves(cache, place, get=fetch):
    """The sea near here from Open-Meteo's marine model, and the answer's age."""
    query = urllib.parse.urlencode({
        'latitude': place['lat'], 'longitude': place['lon'], 'timeformat': 'unixtime', 'forecast_days': 1,
        'length_unit': 'imperial', 'temperature_unit': 'fahrenheit',
        'current': 'wave_height,wave_period,sea_surface_temperature'})
    return cached(cache, 'waves', f'https://marine-api.open-meteo.com/v1/marine?{query}', 900, has('current', dict), get)


def sea_now(data):
    """The waves and the water of the picture."""
    current, scene = data['current'], {}
    try:
        height, period = number(current['wave_height'], 1), number(current['wave_period'])
        scene['waves'] = {'height': height, 'period': period, 'text': f'waves {height:.1f} ft'}
    except (KeyError, TypeError, ValueError):
        pass
    try:
        scene['water'] = f"water {number(current['sea_surface_temperature']):.0f}°"
    except (KeyError, TypeError, ValueError):
        pass
    return scene


def tide_heights(cache, station, now, name, interval, hours, max_age, get=fetch):
    """NOAA's predictions from yesterday on, as (time, feet, 'H' or 'L' for a turn), and the answer's age. It is asked
    for longer than it is kept, so one kept through an outage still covers now in any time zone."""
    first = now.astimezone(dt.timezone.utc) - dt.timedelta(days=1)
    query = urllib.parse.urlencode({
        'station': station, 'product': 'predictions', 'datum': 'MLLW', 'interval': interval, 'units': 'english',
        'time_zone': 'gmt', 'format': 'json', 'begin_date': f'{first:%Y%m%d}', 'range': hours})

    def none(data):  # a station with only highs and lows says so for the curve: kept, not asked again every minute
        return interval != 'hilo' and 'No Predictions data' in str(data)
    data, age = cached(cache, name, f'https://api.tidesandcurrents.noaa.gov/api/prod/datagetter?{query}', max_age,
                       lambda data: has('predictions', list)(data) or none(data), get, key=station, weak=none)
    found = []
    for p in (data or {}).get('predictions') or []:
        try:
            at = dt.datetime.strptime(p['t'], '%Y-%m-%d %H:%M').replace(tzinfo=dt.timezone.utc).timestamp()
            found.append((at, number(p['v'], 2), p.get('type')))
        except (KeyError, TypeError, ValueError):
            continue  # that one alone: runs() leaves the gap
    return found, age


def tides(cache, station, now, get=fetch):
    """A year of highs and lows, which says how unusual one is, and a curve for the days around now: (turns, curve,
    age beyond what is planned)."""
    turns, age = tide_heights(cache, station, now, 'tides-year', 'hilo', 24 * 371, 7 * 86400, get)
    curve, curve_age = tide_heights(cache, station, now, 'tides-30', '30', 120, 6 * 3600, get)
    return ([t for t in turns if t[2] in ('H', 'L')], [[at, feet] for at, feet, _ in curve],
            max(age - 7 * 86400, curve_age - 6 * 3600, 0) if min(age, curve_age) >= 0 else -1)


def level(turns, curve, now):
    """How high the sea is: on NOAA's curve, or without one on the half cosine between two turns, their usual shape."""
    for run in runs(curve, 1800):
        for (at, feet), (later, then) in zip(run, run[1:]):
            if at <= now < later:
                return feet + (then - feet) * (now - at) / (later - at)
    for (at, feet, kind), (later, then, other) in zip(turns, turns[1:]):
        if at <= now < later and kind != other:
            return feet + (then - feet) * (1 - math.cos(math.pi * (now - at) / (later - at))) / 2
    return None


def clock(at):
    return f'{dt.datetime.fromtimestamp(at):%H:%M}'


def tide_now(turns, curve, now):
    """The waterline of the picture, and where it is heading: up or down is what the next turn is, not a slope."""
    feet = level(turns, curve, now)
    coming = next((t for t in turns if t[0] > now), None)
    last = next((t for t in reversed(turns) if t[0] <= now), None)
    if feet is None or not coming or not last:
        return {}
    heights = [t[1] for t in turns]
    minutes = int(coming[0] - now) // 60
    until = f'{minutes // 60}h {minutes % 60:02}m' if minutes >= 60 else f'{minutes}m'
    return {'tide': {'height': number(feet, 2), 'low': min(heights), 'high': max(heights), 'last': last[1],
                     'next': coming[1], 'rising': coming[2] == 'H', 'text': f'{number(feet, 1):.1f} ft',
                     'way': 'Tide coming in' if coming[2] == 'H' else 'Tide going out',
                     'turn': f"{'high' if coming[2] == 'H' else 'low'} in {until}"}}


def tide_row(turns, curve, now, nights):
    """The sea from just before now to a day ahead, its turns marked and the night shaded."""
    start, end = now - 2 * 3600, now + 26 * 3600
    points = [p for p in curve if start - 1800 <= p[0] <= end + 1800]  # to both edges
    marks = [{'at': at, 'value': feet, 'text': f'{number(feet, 1):.1f} ft', 'detail': clock(at), 'above': kind == 'L'}
             for at, feet, kind in turns if start <= at <= end]
    if not points and not marks:
        return []
    return [row('', chart={
        **chart('sea', start, end, [p[1] for p in points] + [m['value'] for m in marks], runs(points, 1800), marks),
        'nights': nights})]


def evening(at):
    """The date on which the night around a time began."""
    return dt.date.fromtimestamp(at - 43200)


def night(at, now):
    return 'tonight' if evening(at) == evening(now) else f'{evening(at):%a} night'


def soon(at, now, ahead):
    return 0 <= (evening(at) - evening(now)).days <= ahead


def tide_events(turns, now):
    """The most unusual high and low of the next three days: beyond all but 3 in 100 of the year's."""
    rows = []
    for kind, name, sign in (('H', 'high', 1), ('L', 'low', -1)):
        ranked = sorted(sign * t[1] for t in turns if t[2] == kind)
        ahead = [t for t in turns if t[2] == kind and now < t[0] <= now + 3 * 86400]
        if len(ranked) < 300 or not ahead:  # less than half a year says little about what is usual
            continue
        at, feet, _ = max(ahead, key=lambda t: sign * t[1])
        if sign * feet > ranked[int(len(ranked) * 0.97)]:
            # tide_row's chart already says the height of a turn it labels: not one at its far edge, and not a low
            # under the boat
            charted = now + (5400 if kind == 'L' else 0) < at <= now + 25 * 3600
            height = '' if charted else f', {number(feet, 1):.1f} ft'
            rows.append(row(f'Unusually {name} tide{height} {dt.datetime.fromtimestamp(at):%a %H:%M}',
                            icon='arrow.up.to.line' if sign > 0 else 'arrow.down.to.line'))
    return rows


def sky_now(sky, place, now):
    """The light of the picture: the sun, the moon and the sun's way across today, by altitude and by x, from 0 at the
    left to 1 at the right as seen looking toward the equator (east to west north of it, west to east south of it). x is
    how far east or west it stands, which never jumps, as an azimuth does for a body passing behind the viewer. All
    computed."""
    lat, lon = place['lat'], place['lon']

    def spot(body, at):
        up, azimuth = sky.place(body, at, lat, lon)
        east = math.cos(math.radians(up)) * math.sin(math.radians(azimuth))
        return {'x': round(0.5 - (east if lat >= 0 else -east) / 2, 4),
                'up': round(up, 2)}
    midnight = dt.datetime.combine(dt.date.fromtimestamp(now), dt.time()).timestamp()
    path = [spot(sky.sun, midnight + i * 1200) for i in range(73)]
    ahead = sky.crossings(now, now + 86400, lat, lon)
    share = sky.lit(now)
    scene = {'sun': spot(sky.sun, now), 'path': [p for p in path if p['up'] > -0.8],
             'moon': {**spot(sky.moon, now), 'lit': round(share, 3), 'limb': round(sky.limb(now, lat, lon), 1),
                      'text': f'{share * 100:.0f}%'}}
    if ahead:
        scene['turn'] = f"{'sunrise' if ahead[0][1] else 'sunset'} {clock(ahead[0][0])}"
    return scene


def nights(sky, place, now):
    """When the sun is down in tide_row's day."""
    start, end = now - 2 * 3600, now + 26 * 3600
    found, down = [], start if sky.place(sky.sun, start, place['lat'], place['lon'])[0] <= -0.833 else None
    for at, rises in sky.crossings(start, end, place['lat'], place['lon']):
        if rises and down is not None:
            found.append([down, at])
        down = None if rises else at
    return found + ([[down, end]] if down is not None else [])


def sky_events(sky, place, now):
    """A full or new moon from the evening before, and the peak of a meteor shower from two evenings before."""
    rows = []
    for angle, text, name in ((180, 'Full moon', 'moonphase.full.moon'), (0, 'New moon, dark sky', 'moonphase.new.moon')):
        at = sky.nearest_phase(angle, now)
        if soon(at, now, 1):
            rows.append(row(f'{text} {night(at, now)}', icon=name))
    for name, at in sky.showers(now, place['lat']):
        if soon(at, now, 2):
            share = sky.lit(at)
            rows.append(row(f'{name} meteors peak {night(at, now)}', icon='sparkles',
                            detail='dark moon' if share < 0.25 else f'moon {share * 100:.0f}% lit'))
    return rows


def in_season(months, month):
    """Whether "5-8", "11-4" (over the new year) or 6 holds this month."""
    first, _, last = str(months).partition('-')
    first, last = int(first), int(last or first)
    if not (1 <= first <= 12 and 1 <= last <= 12):
        raise ValueError(months)
    return (month - first) % 12 <= (last - first) % 12


def seasonal(notes, today):
    """What the machine's own list says to look out for this month, three at a time, others each day."""
    if not isinstance(notes, (list, tuple)):
        return [], 1
    found, wrong = [], 0
    for note in notes:
        try:
            if in_season(note['months'], today.month):
                name = note.get('icon')
                found.append(row(str(note['text']), **({'icon': name} if name in LIFE else {})))
        except (KeyError, TypeError, ValueError, AttributeError):
            wrong += 1
    first = today.toordinal() * 3 % len(found) if len(found) > 3 else 0
    return (found + found)[first:first + min(len(found), 3)], wrong


def beach_card(cache, place, station, weather, notes=(), faces=None, now=None, get=fetch):
    """The beach now as one picture ("scene"), then where the tide is heading and what is worth looking out for. Each
    source fills its part of the scene, and one that fails leaves that part out and is named."""
    now = now or time.time()
    when = dt.datetime.fromtimestamp(now).astimezone()
    scene, events, missing, old = {}, [], [], []
    turns, curve, dark = [], [], []

    def take(name, answer, use, limit=3600):
        """use(data) of an answer that is no older than limit; an older one says nothing about now."""
        data, age = answer or (None, 0)
        if data is None:
            missing.append(name)
        elif not 0 <= age <= limit:
            old.append(f'{name} {ago(age)}' if age > 0 else name)
        else:
            found = tried(name, use, data)
            if found in (None, {}):  # [] is what the alerts give
                missing.append(name)
            return found
        return None
    if place:
        url = f"https://api.weather.gov/alerts/active?point={place['lat']},{place['lon']}"
        answer = tried('alerts', cached, cache, 'alerts', url, 300, has('features', list), get)
        if answer and answer[0]:  # an old one still warns
            warnings = tried('alerts', alert_rows, answer[0])
            if warnings is None:
                missing.append('alerts')
            events += warnings or []
        take('alerts', answer, lambda data: [], 900)
        scene.update(take('weather', weather, air_now) or {})
        sea = tried('waves', waves, cache, place, get)
        # inland the marine model answers with nulls alone: no sea, which is no failure
        if not (sea and sea[0] and all(sea[0]['current'].get(k, 0) is None
                                       for k in ('wave_height', 'wave_period', 'sea_surface_temperature'))):
            scene.update(take('waves', sea, sea_now) or {})
        sky = tried('sky', load, 'sky')
        if sky:
            scene.update(tried('sky', sky_now, sky, place, now) or {})
            dark = tried('sky', nights, sky, place, now) or []
            events += tried('sky', sky_events, sky, place, now) or []
    facing = None if faces in (None, '') else tried('beach faces', number, faces, 1)
    if 'wind' in scene and facing is not None:  # how much of it blows out to sea (1) or in from it (-1)
        scene['wind']['across'] = round(-math.cos(math.radians(scene['wind']['from'] - facing)), 3)
    if station:
        turns, curve, late = tried('tides', tides, cache, station, when, get) or ([], [], 0)
        if late > 3600 or late < 0:
            old.append('tides')
        scene.update(tried('tides', tide_now, turns, curve, now) or {})
        if 'tide' not in scene:
            missing.append('tides')
        events += tried('tides', tide_events, turns, now) or []
    life, wrong = seasonal(notes, when)
    scene['life'] = [r['icon'] for r in life if 'icon' in r]
    # alerts, then what is wrong with the card, then the rest: a short screen cuts the last rows
    rows = [r for r in events if 'color' in r]
    if old:
        rows.append(row(f"out of date: {', '.join(old)}", 'warn'))
    if missing:
        rows.append(row(f"no answer: {', '.join(missing)}", 'warn'))
    if station and 'tide' not in scene:
        rows.append(row('the waterline is not known, only drawn', 'dim'))
    if facing is None and faces not in (None, ''):
        rows.append(row('the way the beach faces cannot be read', 'warn'))
    if wrong:
        rows.append(row(f'{wrong} of the beach notes cannot be read', 'warn'))
    rows += tried('tides', tide_row, turns, curve, now, dark) or []
    rows += [r for r in events if 'color' not in r] + life
    return {'title': (place or {}).get('name') or 'Beach', 'scene': scene, 'rows': rows}


def left(seconds):
    """Time left, rounded down."""
    seconds = max(int(seconds), 0)
    if seconds >= 36 * 3600:
        return f'{seconds // 86400}d'
    return f'{seconds // 3600}h' if seconds >= 3600 else f'{seconds // 60}m'


def load(name, path=None):
    """A module installed beside this one: sky.py, or tokens.py (files/bar-tokens.py)."""
    spec = importlib.util.spec_from_file_location(name, path or Path(__file__).with_name(f'{name}.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def token_row(account, reading, now):
    """The meter and its tick are the longest window's, as is what the color says: quota about to lapse. A shorter
    window that is nearly spent is in the text."""
    name = account.get('target', '?')
    quota = reading(account, now)
    if quota is None:
        return row(f'{name}  ?', 'dim')
    pool = quota['long']
    window, reset, share = pool.get('window') or 0, pool['reset'] - now, number(pool['left'])
    extra = {'target': number(min(max(reset / window, 0), 1), 3)} if window else {}
    color = None
    if quota['behind'] or quota['unstarted']:
        color = 'bad' if reset < 48 * 3600 else 'warn'
    elif share <= 0:
        color = 'dim'
    shown = quota['shown']
    limit = (f"{(shown.get('window') or 0) / 3600:.0f}h limit {number(shown['left']):.0f}% ({left(shown['reset'] - now)})"
             '  ·  ' if shown is not pool else '')
    old = ' (old)' if quota['stale'] else ''
    return row(name, color, detail=f'{limit}{share:.0f}% left{old}, {left(reset)}',
               left=number(pool['left'] / 100, 3), **extra)


def tokens_card(report, now=None, reading=None):
    """One meter per subscription, the idle ones too: how much of its quota is left against what an even spend would
    leave. Past that tick is quota about to lapse."""
    if not report:
        return {'title': 'Tokens', 'rows': [row('tk gave no answer', 'warn')]}
    reading = reading or load('tokens').reading
    now = now or time.time()
    # logged out first: a short screen cuts the last rows
    rows = [row(f"{entry.get('target', '?')}  logged out", 'warn') for entry in report.get('unauthenticated') or []]
    for account in report.get('accounts', []):
        try:
            rows.append(token_row(account, reading, now))
        except (KeyError, TypeError, ValueError, OverflowError):  # a figure that is none: that account alone
            rows.append(row(f"{account.get('target', '?')}  ?", 'dim'))
    return {'title': 'Tokens', 'rows': rows or [row('no subscriptions', 'dim')]}


def clause(text):
    """The first clause of a note written for a full page: no asides in brackets, nothing after a full stop or semicolon."""
    text = re.sub(r'\s*\([^()]*(?:\)|$)', '', text)
    return re.split(r'[;.](?:\s|$)', text.strip(), maxsplit=1)[0]


def unclosed(text):
    """Where the first bracket or quote that is never closed opens, or None. An apostrophe is no quote."""
    opened = []
    for i, c in enumerate(text):
        inside = text[i - 1:i].isalnum() if c == "'" else False
        if opened and c == PAIRS[opened[-1][1]] and not (c == "'" and text[i + 1:i + 2].isalnum()):
            opened.pop()
        elif c in PAIRS and not inside:
            opened.append((i, c))
    return opened[0][0] if opened else None


def brief(text, cut=False):
    """A clause short enough for its column: cut after a comma or a word, never inside brackets or quotes, and then
    with an ellipsis. cut: the text is known to be only a part."""
    if len(text) > NOTE:
        comma, space = text.rfind(', ', NOTE // 2, NOTE), text.rfind(' ', 0, NOTE)
        text, cut = text[:comma if comma > 0 else space if space > 0 else NOTE - 1], True
    while (at := unclosed(text)) is not None:  # one that opens early: its words without the mark
        text, cut = text[:at] + text[at + 1:] if at < NOTE // 2 else text[:at], True
    whole = text.rstrip(' ,:-\u2013\u2014')
    return whole + '\u2026' if cut or whole != text.rstrip() else whole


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
        name, note = re.sub(r' \[.*\]$', '', name), clause(what)  # without who queued it
        if name in found:  # listed and queued: once, with the note that says more
            count -= 1
            if len(note) <= len(found[name][1]):
                continue
        found[name] = needs, note
    groups = {label: [] for _, label, _ in NEEDS}
    for name, (needs, note) in found.items():
        label = next(label for words, label, _ in NEEDS if re.search(words, needs, re.I))
        groups[label].append(row(brief(note), 'dim' if note.startswith('NOT READY') else None, name=name))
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
    rows = stale((now or time.time()) - at, 6 * 3600) + rows
    return {'title': f'{title}  {count}' if count else title, 'wide': True, 'rows': rows,
            **({'detail': f'{unknown} could not be checked'} if unknown else {})}


def standing(lines):
    """What the first Standing: line says, with the lines it wraps onto; None without one."""
    for i, line in enumerate(lines):
        if found := STANDING.match(line):
            parts = [found[1].strip()]
            for more in lines[i + 1:]:
                if BLOCK.match(more):
                    break
                parts.append(more.strip())
            return ' '.join(parts)
    return None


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
        doing = standing(lines)
        found.append((age, row(brief(clause(doing)) if doing else 'nothing standing', None if doing else 'dim', name=name,
                               lead=f'{left(age)} ago' if age >= 60 else 'now')))
    rows = [r for _, r in sorted(found, key=lambda pair: pair[0])]
    if not rows:
        return {'title': 'Agents', 'wide': True, 'rows': [row('no handoff in the last 12 h', 'dim')]}
    rows[0]['gap'] = 4
    return {'title': 'Agents', 'wide': True, 'rows': rows, 'detail': 'by last handoff'}


def calendar_events(app, answer):
    """What calendar.swift's app says. It is started with open(1) so that the calendar access is its own; "events"
    never asks for it."""
    answer.unlink(missing_ok=True)
    try:
        subprocess.run(['/usr/bin/open', '-n', '-g', '-j', '-W', str(app), '--args', 'events', str(answer)],
                       capture_output=True, timeout=20)  # open may fail for an app that answered and quit at once
        return json.loads(answer.read_text())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f'Calendar: {type(error).__name__}', file=sys.stderr)
        return None
    finally:
        answer.unlink(missing_ok=True)


def calendar_card(cache, app, now=None, get=None):
    """The next events of today and of tomorrow, a few of each; without access, only how to give it."""
    title = 'Calendar'
    data, age = cached(cache, 'calendar', str(app), 240,
                       lambda d: isinstance(d, dict) and isinstance(d.get('access'), str) and isinstance(d.get('events'), list),
                       get or (lambda _: calendar_events(app, cache / 'calendar-answer.json')))
    if data is None:
        return {'title': title, 'rows': [row('no answer: see the log', 'warn')]}
    if data['access'] != 'full':
        return {'title': title, 'rows': [row('no access: make calendar-access', 'dim')]}
    now = now or time.time()
    today = dt.date.fromtimestamp(now)
    days = {today: [], today + dt.timedelta(days=1): []}
    for event in sorted(data['events'], key=lambda e: (not e['allDay'], e['start'])):
        if event['end'] <= now and event['start'] < now:  # over; one of no length stays until its time
            continue
        day = max(dt.date.fromtimestamp(event['start']), today)  # begun before today: today's
        if day in days:
            when = ('all day' if event['allDay'] else 'now' if event['start'] <= now
                    else dt.datetime.fromtimestamp(event['start']).strftime('%H:%M'))
            days[day].append(row(event['title'] or '(no title)', detail=when))
    first, second = days.values()

    def few(rows):
        more = len(rows) - EACH
        return rows if more <= 0 else rows[:EACH] + [row(f'+{more} more', 'dim', hidden=more)]

    rows = few(first) or [row('nothing more today' if second else 'nothing today or tomorrow', 'dim', hidden=0)]
    if second:
        rows += [row('Tomorrow', 'dim', hidden=0)] + few(second)
    return {'title': title, 'rows': stale(age, 900) + rows}


def tried(title, call, *args):
    """What call gives, or None after an error, which the log has: one source's surprise is that source's alone."""
    try:
        return call(*args)
    except Exception as error:  # whatever it is, the rest still shows
        print(f'{title}: {error!r}', file=sys.stderr)
        return None


def guarded(title, card, *args):
    """A card, or one saying that it failed."""
    return tried(title, card, *args) or {'title': title, 'rows': [row('failed: see the log', 'warn')]}


def clean(value):
    """One line of text Swift can read: one string it cannot (a lone surrogate, a number) would reject the whole file."""
    text = str(value).encode('utf-8', 'replace').decode()
    return re.sub(r'\s*[^\S ]\s*', ' ', text).strip()[:200]  # line breaks and tabs; spaces that align stay


def readable(board):
    board['clocks'] = [{k: clean(c.get(k) or '') for k in ('label', 'timezone')}
                       for c in board['clocks'] if isinstance(c, dict)]
    board['cards'] = tidy(board['cards'])
    return board


def tidy(value):
    """The same, its strings cleaned."""
    if isinstance(value, dict):
        return {k: tidy(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [tidy(v) for v in value]
    return clean(value) if isinstance(value, str) else value


def located(location):
    """The place, rounded to about a kilometre (all a forecast needs, and all that leaves this machine), or {} when none
    is set; an error for one that cannot be read, a misspelt or missing lat or lon included."""
    if not location:
        return {}
    try:
        return {**location, 'lat': number(location.get('lat'), 2), 'lon': number(location.get('lon'), 2)}
    except (TypeError, ValueError, AttributeError) as error:
        raise ValueError(f'lat or lon is not a number ({type(error).__name__})') from None  # never the typed value


def collect(config, cache, home):
    place, station = config.get('location') or {}, str(config.get('tide_station') or '')
    cards, weather = [], None
    clocks = config.get('clocks') or []
    if not (isinstance(clocks, list) and all(isinstance(c, dict) for c in clocks)):
        cards.append({'title': 'Clocks', 'rows': [row('the clocks cannot all be read', 'warn')]})
        clocks = clocks if isinstance(clocks, list) else []
    place = tried('location', located, place)
    unread = place is None
    if place:
        weather = tried('Weather', forecast, cache, place)
    if place or station:
        cards.append(guarded('Beach', beach_card, cache, place, station, weather, config.get('beach_notes') or [],
                             config.get('beach_faces')))
        if unread:  # else its weather and alerts would be gone without a word
            cards[-1]['rows'].insert(0, row('the location cannot be read', 'warn'))
    if config.get('calendar') is True:
        app = home / '.local/share/laptop-setup/widgets/DesktopCalendar.app'
        cards.append(guarded('Calendar', calendar_card, cache, app))
    local = home / '.local/bin'
    cards.append(guarded('Tokens', tokens_card, run_json([str(local / 'delegate'), 'tokens', '--json'])))
    # last of the left column: a short screen cuts it
    if place:
        cards.append(guarded('Forecast', weather_card, *(weather or (None, 0))))
    elif unread:
        cards.append({'title': 'Forecast', 'rows': [row('the location cannot be read', 'warn')]})
    cards.append(guarded('Waiting on you', todo_card, home / '.cache/laptop-setup'))
    cards.append(guarded('Agents', agents_card, home / '.local/state/agent-handoff'))
    return readable({'generated': time.time(), 'clocks': clocks, 'cards': cards})


def main(argv):
    os.umask(0o077)  # what it writes can name events and agents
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
