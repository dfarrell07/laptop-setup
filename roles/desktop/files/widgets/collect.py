#!/usr/bin/env python3
"""Gather what the macOS desktop widgets show into one JSON file that Widgets.swift draws.

Usage: collect.py CONFIG.json OUT.json. CONFIG: {"location": {"name", "lat", "lon"}, "marine_zone": "ANZ335", "tide_station": "1234567",
"beach_animals": [{"name", "icon", "chance": [12 percentages, January first], "where"?, "note"?, "lines"?: {"11-2": the detail line in those months, ...}}], "beach_faces":
degrees, "wave_depth": metres, "bar_height": points (Widgets.swift alone reads it), "calendar": true for the Calendar
card (calendar.swift reads the events)}; an empty location or station leaves its part out. OUT: {"cards": [{"title", "detail"?, "color"?, "rows":
[{"text", "detail"?, "color"?, "icon"?, "left"?, "target"?, "days"?, "chart"?, "legend"?, "body"?, "name"?, "lead"?,
"gap"?, "season"?, "note"?, "spare"?, "times"?}], "column"?, "bare"? (no heading), "scene"?}]}; icon is an SF Symbol or one of LIFE, days the
coming days side by side,
chart a curve (see chart()), legend pairs of a swatch and what it means, body the rows of text that wrap under a heading,
season a chance now within its year (see animals()), note a line under it where there is room, spare a row that a short
screen leaves out, times when quota is back (see token_row()),
scene the picture of the beach (see beach_card()). A row with a name is a list's: lead, name and text in columns, gap
points below the one above. column: 2 is the screen's middle, one card from top to bottom, 3 the one beside it, else the
left. A card's color is that of its detail.
Temperatures are in degrees Celsius. Network answers are cached beside OUT and a source that fails keeps its last answer,
marked with its age. "generated" is when it was written: the viewer says so when that is old. A card that fails says so
and leaves the others.
"""
from collections import Counter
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
           95: 'Thunderstorm', 96: 'Thunderstorm, hail', 97: 'Heavy thunderstorm', 99: 'Thunderstorm, hail'}
# SF Symbols for the codes above, by day and by night
ICONS = {0: ('sun.max.fill', 'moon.stars.fill'), 1: ('sun.max.fill', 'moon.stars.fill'),
         2: ('cloud.sun.fill', 'cloud.moon.fill'), 3: ('cloud.fill',) * 2,
         **dict.fromkeys((45, 48), ('cloud.fog.fill',) * 2), **dict.fromkeys((51, 53, 55), ('cloud.drizzle.fill',) * 2),
         **dict.fromkeys((56, 57, 66, 67), ('cloud.sleet.fill',) * 2),
         **dict.fromkeys((61, 63), ('cloud.rain.fill',) * 2), **dict.fromkeys((65, 82), ('cloud.heavyrain.fill',) * 2),
         **dict.fromkeys((71, 73, 75, 77, 85, 86), ('cloud.snow.fill',) * 2),
         **dict.fromkeys((80, 81), ('cloud.sun.rain.fill', 'cloud.moon.rain.fill')),
         **dict.fromkeys((95, 96, 97, 99), ('cloud.bolt.rain.fill',) * 2)}
COMPASS = ('N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW')
# the drawings Widgets.swift has for an animal; any other name gets a plain one
# Rows keep the field-guide key. The scene and the catch list need only the broad kind.
LIFE = {key: kind for kind, names in {
    'bird': 'gannet loon scoter pelican osprey sanderling willet '
            'laughinggull ringbill cormorant royaltern turnstone oystercatcher skimmer egret',
    'whale': 'rightwhale humpback', 'shell': 'shellbed eggcase coquina sharktooth whelk sanddollar seastar',
    'turtle': 'seaturtle turtletracks',
    'jellyfish': 'jelly manowar combjelly', 'crab': 'ghostcrab molecrab horseshoe fiddler', 'shark': '',
    'fish': 'smallshark dogfish whiting blackdrum reddrum speckledtrout bluefish spot '
            'croaker sheepshead flounder spanish kingmackerel pompano weakfish stingray puffer',
    'leaper': 'mullet',
    'dolphin': '', 'seal': '', 'ray': '', 'butterfly': 'monarch',
}.items() for key in [kind, *names.split()]}
STANDING = re.compile(r'^[ \t]*(?:[-*] )?Standing:[ \t]*(\S.*)')  # as agent-handoff reads it
# what a step needs from the owner, the first match naming its group; anything else is "in person"
NEEDS = (('root', 'root password', 'lock.fill'), ('touch|yubikey', 'YubiKey', 'key.fill'),
         ('browser|sso|login', 'browser', 'globe'), ('review', 'review', 'arrow.triangle.pull'),
         ('', 'in person', 'hand.raised.fill'))
NOTE = 160  # characters of a note: more than its column shows, so the viewer cuts it at the edge
PAIRS = {'(': ')', '[': ']', '{': '}', '"': '"', '`': '`', '“': '”', "'": "'"}
# a line that starts something else, so the one before it has not wrapped onto it
BLOCK = re.compile(r'\s*(?:$|#|\||```|[-*+] |\d+[.)] )|[A-Z][\w /-]{0,30}:(?:\s|$)')


def row(text, color=None, **extra):
    return {'text': text, **({'color': color} if color else {}), **extra}


def finite(value):
    """A finite number: one NaN would make the whole file unreadable to Swift."""
    value = float(value)
    if not math.isfinite(value):
        raise ValueError(value)
    return value


def number(value, digits=0):
    return round(finite(value), digits) + 0.0  # never -0


def weather_code(value):
    return value if type(value) in (int, float) and value in WEATHER else None


def icon(code, day=True):
    return ICONS.get(weather_code(code), ('cloud.fill',) * 2)[0 if day else 1]


def chart(kind, start, end, values, points, marks):
    """What a curve needs: its time span, the scale (the lowest and highest of values, which may cover more than this
    curve), its unbroken runs of [time, value] points and the marked ones: {"at", "value", "text", "detail"?, "icon"?}."""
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
    rows, bad, seen = [], 0, set()
    for feature in data['features']:  # an update has a new id and names the messages it replaces, in either field
        try:
            seen.update(old['identifier'] for old in feature['properties'].get('references') or [])
            for text in (feature['properties'].get('parameters') or {}).get('expiredReferences') or []:
                seen.update(entry.split(',')[1] for entry in text.split() if entry.count(',') == 2)
        except (AttributeError, KeyError, TypeError):
            continue
    for feature in data['features']:
        try:
            info = dict(feature.get('properties') or {})
            key = info.get('id') or feature.get('id')
            if isinstance(key, str) and key:
                if key in seen:
                    continue
                seen.add(key)
            if info.get('urgency') == 'Past':  # the notice that a watch or warning has given way
                continue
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
                late = time.time() - end.timestamp()
                if late >= (0 if info.get('ends') else 12 * 3600):  # over, in an answer kept through an outage
                    continue
                due = 'until' if info.get('ends') else 'update overdue since' if late >= 0 else 'update due'
                suffix = f' {due} {end.astimezone():%a %H:%M}'
            except (AttributeError, TypeError, ValueError, OverflowError):
                pass  # a date that cannot be read: the alert without it
        if onset := info.get('onset'):
            try:
                start = dt.datetime.fromisoformat(onset.replace('Z', '+00:00'))
                if start.timestamp() > time.time():
                    first = start.astimezone()
                    if info.get('ends') and suffix:  # a short screen cuts a long row, and the end matters most
                        last = end.astimezone()
                        suffix = f" {first:%a %H:%M}\u2013{last:{'%H:%M' if last.date() == first.date() else '%a %H:%M'}}"
                    else:
                        # no end: the deadline stays first, as a short screen cuts the row's tail
                        suffix = f'{suffix}, starts {first:%a %H:%M}' if suffix else f' starts {first:%a %H:%M}'
            except (AttributeError, TypeError, ValueError, OverflowError, OSError):
                pass
        rows.append(row(f"{info.get('event', 'Alert')}{suffix}", color, icon='exclamationmark.triangle.fill'))
    rows.sort(key=lambda r: r['color'] != 'bad')  # a short screen cuts the last first
    return rows + ([row('an alert cannot be read', 'warn')] if bad else [])


def empty_current(data):
    return all(value is None for key, value in data['current'].items() if key not in ('time', 'interval'))


def forecast(cache, place, get=fetch):
    """Open-Meteo's weather here, now and for five days, and its age. Two cards read it."""
    query = urllib.parse.urlencode({
        'latitude': place['lat'], 'longitude': place['lon'], 'timezone': 'auto', 'forecast_days': 5,
        'wind_speed_unit': 'mph', 'timeformat': 'unixtime',
        'current': 'temperature_2m,apparent_temperature,weather_code,cloud_cover,wind_speed_10m,wind_direction_10m,'
                   'wind_gusts_10m',
        'hourly': 'temperature_2m,weather_code,is_day,precipitation_probability,'
                  'wind_speed_10m,wind_direction_10m,wind_gusts_10m,visibility',
        'daily': 'weather_code,temperature_2m_max,temperature_2m_min'})
    return cached(cache, 'weather', f'https://api.open-meteo.com/v1/forecast?{query}', 900, has('current', dict), get,
                  weak=lambda data: empty_current(data) and not forecast_rows(data, time.time()))


# mildest first: clear, cloud, rain by strength, fog, snow and freezing rain, thunder
SKY = (0, 1, 2, 3, 51, 53, 55, 61, 63, 65, 45, 48, 77, 71, 73, 56, 66, 75, 57, 67, 95, 97, 96, 99)
SHOWERS = {80: 61, 81: 63, 82: 65, 85: 71, 86: 75}  # each as strong as the steady fall it stands for


def forecast_hours(hours, start, end):
    """Give the first sample of each local three-hour block its end, even when midnight is skipped."""
    previous = None
    for i, at in enumerate(hours['time']):
        try:
            when = dt.datetime.fromtimestamp(at)
            block = when.date(), when.hour // 3
            first = block != previous and (previous is not None or when.hour % 3 == 0)  # not a part block
            previous = block
            if start <= at <= end:
                until = (when + dt.timedelta(hours=3 - when.hour % 3)).timestamp() if first else None
                yield i, at, when, until
        except (TypeError, ValueError, OverflowError, OSError):
            continue


def samples(hours, key, start, end, ending=False, valid=None):
    """(index, value) pairs in [start, end) or hour-ending (start, end], and whether every expected hour is present."""
    times, values = hours.get('time'), hours.get(key)
    if not isinstance(times, list) or not isinstance(values, list):
        return [], False
    found, seen = [], set()
    for i, (t, v) in enumerate(zip(times, values)):
        if type(t) in (int, float) and (start < t <= end if ending else start <= t < end):
            if valid is None or valid(v):
                found.append((i, v))
                seen.add(t)
    count = round((end - start) / 3600)
    expected = {start + h * 3600 for h in (range(1, count + 1) if ending else range(count))}
    return found, bool(expected) and expected <= seen


def hour_icon(hours, start, end=None):
    """The worst sky in this block, by day or night as in that hour. A tie keeps the first.
    Cloud and fog are instants, precipitation and thunder are hour-ending."""
    end = start + 10800 if end is None else end
    instant, instant_ok = samples(hours, 'weather_code', start, end, valid=lambda c: weather_code(c) is not None)
    ending, ending_ok = samples(hours, 'weather_code', start, end, ending=True,
                                valid=lambda c: weather_code(c) is not None)
    picks = [(i, c) for i, c in instant if c < 50] + [(i, c) for i, c in ending if c >= 50]
    if not picks:
        return ''  # Swift expects a string, even when there is no symbol to show
    index, code = max(picks, key=lambda pick: SKY.index(SHOWERS.get(pick[1], pick[1])))
    if not (instant_ok and ending_ok) and code < 45:
        return ''
    days = hours.get('is_day') if isinstance(hours.get('is_day'), list) else []
    day = days[index] if index < len(days) else None
    if day is None and icon(code) != icon(code, False):
        return ''
    return icon(code, day)


def hours_row(hours, now):
    """The temperature over the next 24 hours, marked every three; nothing when the answer lacks them."""
    start = now // 3600 * 3600
    points, marks = [], []
    for i, at, when, until in forecast_hours(hours, start, start + 86400):
        try:
            value = number(hours['temperature_2m'][i], 1)
            points.append([at, value])
            if until is not None:
                marks.append({'at': at, 'value': value, 'text': f'{number(value):.0f}°', 'detail': f'{when:%H}',
                              'icon': hour_icon(hours, at, until)})
        except (TypeError, IndexError, ValueError, OverflowError):
            continue  # an hour without a number is a gap, not the end of the curve
    return [row('', chart=chart('heat', start, start + 86400, [value for _, value in points], runs(points, 3600),
                                marks))] if points else []


def hour_marks(hours, start, end, faces):
    """Every third hour between start and end: the temperature, the sky and the wind, and whether that blows onto the
    beach that looks toward the bearing faces ('on'), off it ('off') or along it."""
    found = []
    for i, at, _, until in forecast_hours(hours, start, end):
        if until is None:
            continue
        mark = {}
        # Fog and visibility are instants. Thunder, gusts and rain probability are hour-ending.
        if any(weather_code(c) in (45, 48) for _, c in samples(hours, 'weather_code', at, until)[0]):
            mark['fog'] = True
        if any(type(v) in (int, float) and 0 <= v < 1852 for _, v in samples(hours, 'visibility', at, until)[0]):  # 1 nm
            mark['low_vis'] = True
        if any(weather_code(c) in (95, 96, 97, 99)
               for _, c in samples(hours, 'weather_code', at, until, ending=True)[0]):
            mark['thunder'] = True
        gusts, complete = samples(hours, 'wind_gusts_10m', at, until, ending=True,
                                  valid=lambda g: type(g) in (int, float) and 0 <= g <= 999)
        if gusts:
            mark['gust'] = f'{number(max(g for _, g in gusts)):.0f}' + ('' if complete else '+')
        try:
            mark['temp'] = f"{number(hours['temperature_2m'][i]):.0f}°"
        except (TypeError, IndexError, KeyError, ValueError, OverflowError):
            if not mark:
                continue
            mark['temp'] = ''  # Swift requires a string. Keep the warnings even without a temperature.
        mark.update(at=at, icon=hour_icon(hours, at, until))
        chances, complete = samples(hours, 'precipitation_probability', at, until, ending=True,
                                    valid=lambda p: type(p) in (int, float) and 0 <= p <= 100)
        if chances:
            rain = number(max(p for _, p in chances) / 100, 2)
            if complete or rain > 0:
                mark['rain'] = rain
        try:
            mph = number(hours['wind_speed_10m'][i])
            mark['mph'] = f'{mph:.0f}'
        except (TypeError, IndexError, KeyError, ValueError, OverflowError):
            mph = None
        try:
            mark['from'] = source = number(hours['wind_direction_10m'][i])
            if mph is not None and mph > 0 and faces is not None:
                onto = math.cos(math.radians(source - faces))
                mark['shore'] = 'on' if onto > 0.5 else 'off' if onto < -0.5 else 'side'
        except (TypeError, IndexError, KeyError, ValueError, OverflowError):
            pass  # no direction known: the speed still shows
        found.append(mark)
    return found


def unite(beach, ahead, hours, place):
    """The tide and the weather as one band on the beach card, over the coming day: how the beach will be, read
    together. The forecast card then keeps only the days."""
    tide = next((r['chart'] for r in beach['rows'] if (r.get('chart') or {}).get('kind') == 'sea'), None)
    if not tide:
        return
    marks = hour_marks(hours, tide['start'], tide['end'], (beach.get('scene') or {}).get('shore_faces'))
    if not marks:
        return
    sun = load('sky').crossings(tide['start'], tide['end'], place['lat'], place['lon'])
    tide |= {'hours': marks,
             'sun': [[at, int(rises), ('↑' if rises else '↓') + clock(at)] for at, rises in sun]}
    ahead['rows'] = [r for r in ahead['rows'] if (r.get('chart') or {}).get('kind') != 'heat']


def day_rows(data, now):
    """The coming days, side by side in one row."""
    days, found = data['daily'], []
    for i, day in enumerate(days['time']):
        try:
            low, high = (number(days[f'temperature_2m_{end}'][i]) for end in ('min', 'max'))
            # midnight there, as if it were UTC (open-meteo's rule for unixtime days)
            date = dt.datetime.fromtimestamp(day + data['utc_offset_seconds'], dt.timezone.utc)
            if day + 86400 > now:  # else over, in an answer kept through an outage
                found.append({'name': f'{date:%a}', 'icon': icon(days['weather_code'][i]), 'low': low, 'high': high})
        except (TypeError, IndexError, ValueError, OverflowError, OSError):
            continue  # a day without its numbers: the others still show
    return [row('', days=found)] if found else []


def forecast_rows(data, now):
    rows = []
    for part in (lambda: hours_row(data['hourly'], now), lambda: day_rows(data, now)):
        try:
            rows += part()
        except (KeyError, TypeError, ValueError):
            pass  # that part alone
    return rows


def weather_card(data, age, now=None):
    """The days ahead; how it is now is the beach card's. A further kind of forecast is one more list of rows here."""
    rows = forecast_rows(data, now or time.time())
    # its age first, as on every card: a short screen cuts the last rows
    # bare: it needs no heading. Last in the right column
    return {'title': 'Forecast', 'bare': True, 'column': 3, 'rows': stale(age, 3600) + rows if rows else [row('no weather answer', 'warn')]}


def air_now(data):
    """The sky and the wind of the picture, from Open-Meteo's current conditions."""
    current, scene = data['current'], {}

    def optional(key, read=number):
        try:
            return read(current[key])
        except (KeyError, TypeError, ValueError, OverflowError):
            return None

    temp, feels = optional('temperature_2m', finite), optional('apparent_temperature')
    code, cover = weather_code(current.get('weather_code')), optional('cloud_cover')
    if code is not None or cover is not None:  # Widgets.swift requires a cloud fraction whenever air is present
        kind = ('' if code is None else 'storm' if code >= 95 else 'snow' if code in (71, 73, 75, 77, 85, 86)
                else 'fog' if code in (45, 48) else 'rain' if code >= 51 else '')
        detail = [WEATHER.get(code), f'feels {feels:.0f}°' if feels is not None else None]
        if cover is None:  # the code says what the sky is
            cover = 100 if code == 3 or kind else 50 if code == 2 else 0
        scene['air'] = {'text': f'{number(temp):.0f}°C' if temp is not None else '—',
                        'detail': ', '.join(filter(None, detail)),
                        'cloud': min(max(cover / 100, 0), 1), 'kind': kind,
                        'heavy': code in (65, 75, 82, 95, 96, 97, 99)}
    mph = optional('wind_speed_10m', finite)
    if mph is not None:
        speed = number(mph)
        scene['wind'] = {'speed': speed, 'text': f'{speed:.0f} mph', 'gusts': ''}
        source = optional('wind_direction_10m')
        if speed > 0 and source is not None:
            scene['wind']['from'] = source
            scene['wind']['text'] += ' ' + COMPASS[int((source + 22.5) % 360 // 45)]
            # biting insects stay down in the cold and in a stiff wind
            scene['wind']['buggy'] = mph < 10 and temp is not None and temp >= 18
        gust = optional('wind_gusts_10m')
        if gust is not None and gust > speed:
            scene['wind']['gusts'] = f'gusts {gust:.0f}'
    return scene


def waves(cache, place, get=fetch):
    """The sea near here from Open-Meteo's marine model, and the answer's age."""
    query = urllib.parse.urlencode({
        'latitude': place['lat'], 'longitude': place['lon'], 'timeformat': 'unixtime', 'forecast_days': 1,
        'length_unit': 'imperial', 'temperature_unit': 'celsius',
        'current': 'wave_height,wave_period,sea_surface_temperature'})
    return cached(cache, 'waves', f'https://marine-api.open-meteo.com/v1/marine?{query}', 900, has('current', dict), get,
                  weak=empty_current)


def wavelength(period, depth):
    """Metres from crest to crest in water this deep: linear wave theory, L = gT²/2π tanh(2πd/L)."""
    deep = length = 9.81 * period ** 2 / (2 * math.pi)
    for _ in range(60):  # the mean of two steps: they fall on either side of it
        length = (length + deep * math.tanh(2 * math.pi * depth / length)) / 2
    return length


def water_year(cache, place, now, water, get=fetch):
    """This water among the last year's daily means here, as the animals' chances are shown; None when not known."""
    day, today = dt.timedelta(days=1), dt.date.fromtimestamp(now)
    query = urllib.parse.urlencode({
        'latitude': place['lat'], 'longitude': place['lon'], 'hourly': 'sea_surface_temperature',
        'temperature_unit': 'celsius', 'start_date': today - 366 * day, 'end_date': today - 2 * day})
    data, age = cached(cache, 'water-year', f'https://marine-api.open-meteo.com/v1/marine?{query}', 7 * 86400,
                        has('hourly', dict), get, key=f"{place['lat']},{place['lon']}")
    days = {}
    for at, value in zip(data['hourly']['time'], data['hourly']['sea_surface_temperature']) if data else ():
        if value is not None:
            days.setdefault(at[:10], []).append(finite(value))
    means = [sum(v) / len(v) for _, v in sorted(days.items())]
    if len(means) < 300 or age > 14 * 86400:  # not a year's range, or one kept too long through an outage
        return None
    low, high = min(*means, water), max(*means, water)
    change = water - sum(means[-14:]) / 14
    return {'now': water, 'low': low, 'high': high, 'text': f'{number(water):.0f}\u00b0C', 'least': f'{number(low):.0f}\u00b0',
            'most': f'{number(high):.0f}\u00b0', 'trend': (change > 0.7) - (change < -0.7)}


def sea_now(data, depth=3):
    """The waves and the water of the picture."""
    current, scene = data['current'], {}
    try:
        height = float(current['wave_height'])
        if height < 0:
            raise ValueError(height)
        height = number(height, 1)
        # Swift needs a number even when there is no period to show, as for calm water.
        scene['waves'] = {'height': height, 'period': 0, 'text': f'{height:.1f} ft'}
        if depth > 0:
            feet = finite(depth / 0.3048)
            scene['waves'] |= {'depth_ft': feet, 'depth': f'{feet:.0f} ft'}
        period = finite(current['wave_period'])
        if height > 0 and period > 0 and depth > 0:  # the length holds at `depth`, longer in deep water
            scene['waves'] |= {'every': f'{period:.0f} s', 'length': f'{wavelength(period, depth) / 0.3048:.0f} ft',
                               # as long as they get, where the water is deep; and they break in about H / 0.78 of water
                               'offshore': number(wavelength(period, 2000) / wavelength(period, depth), 2),
                               'far': f'{wavelength(period, 2000) / 0.3048:.0f} ft', 'breaks': number(height / 0.78, 1)}
        scene['waves']['period'] = period
    except (KeyError, TypeError, ValueError, ArithmeticError):
        pass
    try:
        scene['water_c'] = number(current['sea_surface_temperature'], 1)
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


def station_name(cache, station, get=fetch):
    """What NOAA calls the tide station, so the picture can say whose water it is."""
    url = f'https://api.tidesandcurrents.noaa.gov/mdapi/prod/webapi/stations/{urllib.parse.quote(station)}.json'
    data, _ = cached(cache, 'tide-station', url, 30 * 86400, has('stations', list), get, key=station)
    return str(data['stations'][0]['name'])[:40] if data and data['stations'] else None


def tide_pair(turns, now):
    """The turns bracketing now. Allow six hours beyond a diurnal half tide for unequal halves."""
    for last, coming in zip(turns, turns[1:]):
        if last[0] <= now < coming[0] and last[2] != coming[2] and coming[0] - last[0] <= 18 * 3600:
            return last, coming
    return None


def level(turns, curve, now):
    """How high the sea is: on NOAA's curve, or without one on the half cosine between two turns, their usual shape."""
    for run in runs(curve, 1800):
        for (at, feet), (later, then) in zip(run, run[1:]):
            if at <= now < later:
                return feet + (then - feet) * (now - at) / (later - at)
    if curve and curve[0][0] <= now <= curve[-1][0]:
        return dict(curve).get(now)  # a hole in the curve: nothing made up to fill it
    if pair := tide_pair(turns, now):
        (at, feet, _), (later, then, _) = pair
        return feet + (then - feet) * (1 - math.cos(math.pi * (now - at) / (later - at))) / 2
    return None


def clock(at):
    return f'{dt.datetime.fromtimestamp(at):%H:%M}'


def countdown(seconds):
    """Time to go, to the minute: what the picture counts down to is hours away."""
    minutes = int(seconds) // 60
    return f'{minutes // 60}h {minutes % 60:02}m' if minutes >= 60 else f'{minutes}m'


def tide_now(turns, curve, now):
    """The waterline of the picture, and where it is heading: up or down is what the next turn is, not a slope."""
    feet = level(turns, curve, now)
    if feet is None:
        return {}
    pair = tide_pair(turns, now)
    heights = [t[1] for t in turns]
    if not pair:
        # Swift requires a direction in "tide". Keep the curve's waterline separate.
        heights.extend(p[1] for p in curve)
        return {'waterline': {'height': number(feet, 2), 'low': min(heights), 'high': max(heights)}}
    last, coming = pair
    low, high = sorted((last[1], coming[1]))  # this tide's ends
    at = min(max(feet, low), high)
    return {'tide': {'height': number(feet, 2), 'low': min(heights), 'high': max(heights), 'last': last[1],
                     'estimated': not (curve and curve[0][0] <= now <= curve[-1][0]),
                     'rising': coming[2] == 'H', 'from': number(low, 2), 'to': number(high, 2),
                     'top': f'{number(high, 1):.1f} ft', 'bottom': f'{number(low, 1):.1f} ft',
                     'level': f'{number(feet, 1):.1f} ft', 'at': coming[0],
                     'togo': f"{number(high - at if coming[2] == 'H' else at - low, 1):.1f} of {number(high - low, 1):.1f} ft to go",
                     'until': f"{'high' if coming[2] == 'H' else 'low'} water in {countdown(coming[0] - now)}"}}


def tide_row(turns, curve, now):
    """The sea from just before now to a day ahead, its next turns marked."""
    local = dt.datetime.fromtimestamp(now)
    block = local.replace(hour=local.hour // 3 * 3, minute=0, second=0, microsecond=0, fold=0)
    start, end = min(now - 2 * 3600, block.timestamp()), now + 26 * 3600
    points = [p for p in curve if start - 1800 <= p[0] <= end + 1800]  # to both edges
    marks = [{'at': at, 'value': feet, 'text': f"{'High' if kind == 'H' else 'Low'} {clock(at)}",
              'detail': f'{number(feet, 1):.1f} ft'} for at, feet, kind in turns if now < at <= end]
    if not points and not marks:
        return []
    return [row('', chart=chart('sea', start, end, [p[1] for p in points] + [m['value'] for m in marks],
                                runs(points, 1800), marks))]


def evening(at):
    """The date on which the night around a time began."""
    return dt.date.fromtimestamp(at - 43200)


def night(at, now):
    return 'tonight' if evening(at) == evening(now) else f'{evening(at):%a} night'


def soon(at, now, ahead):
    return at >= now and (evening(at) - evening(now)).days <= ahead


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
            rows.append(row(f'Unusually {name} tide, {number(feet, 1):.1f} ft {dt.datetime.fromtimestamp(at):%a %H:%M}',
                            icon='arrow.up.to.line' if sign > 0 else 'arrow.down.to.line'))
    return rows


def sky_now(sky, place, now, facing=None):
    """The sun and the moon of the picture, which looks out to sea: bearings are from the way the beach faces, 0 straight
    ahead, negative to the left, beyond 90 behind the viewer. up is the altitude, which the light follows; past and ahead
    are the path over the sky as runs of [bearing, altitude], of this pass or, below the horizon, of the next one; rise and
    set are where that one meets the horizon. One that neither rises nor sets within a day or so has no countdown."""
    lat, lon = place['lat'], place['lon']
    if facing is None:
        facing = 180 if lat >= sky.noon_declination(now, lon) else 0

    def body(where, name):
        def spot(at):
            altitude, azimuth = sky.place(where, at, lat, lon)
            return [round(sky.turn(azimuth - facing), 2), round(altitude, 2)]

        def path(start, end):
            steps = max(int((end - start) // 900), 1)
            found = []
            for point in (spot(start + (end - start) * i / steps) for i in range(steps + 1)):
                if not found or abs(point[0] - found[-1][-1][0]) > 180:  # straight behind: from one edge to the other
                    found.append([])
                found[-1].append(point)
            return found
        crossings = sky.crossings(now - 26 * 3600, now + 52 * 3600, lat, lon, where)  # the moon's can be 25 hours apart
        coming = next((c for c in crossings if c[0] > now), None)
        bearing, up = spot(now)
        found = {'up': up, 'bearing': bearing, 'below': coming[1] if coming else up < -0.833}
        if not coming:
            return {**found, **({} if found['below'] else {'past': path(now - 43200, now), 'ahead': path(now, now + 43200)})}
        found['at'] = coming[0]
        found['text'] = f"{name}{'rise' if coming[1] else 'set'} {countdown(coming[0] - now)}"
        ends = [c for c in crossings if c[0] >= coming[0]] if coming[1] else [
            *[c for c in crossings if c[0] <= now][-1:], coming]
        for at, rises in ends[:2]:
            found['rise' if rises else 'set'] = spot(at)[0]
        start = ends[0][0] if ends[0][1] else now - 43200
        end = next((at for at, rises in ends if not rises), start + 43200)
        return {**found, 'past': path(start, now) if not coming[1] else [], 'ahead': path(max(now, start), end)}
    return {'faces': facing, 'sun': body(sky.sun, 'sun'),
            'moon': {**body(sky.moon, 'moon'), 'lit': round(sky.lit(now), 3), 'limb': round(sky.limb(now, lat, lon), 1)}}


def sky_events(sky, place, now):
    """Upcoming moon phases and meteor peaks over the next one and two nights respectively."""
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


def percent(chance):
    return f'{chance:.0f}%' if chance >= 1 or chance <= 0 else f'{max(chance, 0.1):.1f}%'


def chance_on(chances, day):
    """A year's twelve chances, each that of the middle of its month, on this day."""
    length = (dt.date(day.year + day.month // 12, day.month % 12 + 1, 1) - dt.date(day.year, day.month, 1)).days
    at = day.month - 1.5 + (day.day - 0.5) / length
    first = math.floor(at)
    return chances[first % 12] + (chances[(first + 1) % 12] - chances[first % 12]) * (at - first)


def line_for(lines, month):
    """The line of the range of months, such as "11-2" or "6", that holds this month, or None."""
    found = None
    for months, line in (lines or {}).items():
        ends = [int(end) for end in str(months).split('-')]
        if len(ends) > 2 or not all(1 <= end <= 12 for end in ends) or not isinstance(line, str):
            raise ValueError(months)
        if found is None and (month - ends[0]) % 12 <= (ends[-1] - ends[0]) % 12:
            found = line
    return found


def animals(given, today):
    """What the machine's own list says can be seen now, and how many of its entries cannot be read. First those
    both likely and near their own best of the year: what to look out for now. A rare one at its peak stays below. season is the chance now between the year's lowest and highest.
    Fish have their own part. A short screen shows three animals and two catches."""
    if not isinstance(given, (list, tuple)):
        return [], 1
    today = dt.date(today.year, today.month, today.day)
    groups, wrong = {False: [], True: []}, 0
    for one in given:
        try:
            chances = [number(chance, 2) for chance in one['chance']]
            if len(chances) != 12 or min(chances) < 0 or max(chances) > 100:
                raise ValueError(chances)
            name, drawing = str(one['name']), str(one.get('icon') or '')
            low, high, now = min(chances), max(chances), chance_on(chances, today)
            if now < 0.05:
                continue
            change = chance_on(chances, today + dt.timedelta(days=15)) - now
            trend = 0 if high == low or abs(change) < (high - low) * 0.05 else 1 if change > 0 else -1
            about = line_for(one.get('lines'), today.month) or '. '.join(
                str(one[k])[:1].upper() + str(one[k])[1:] for k in ('where', 'note') if one.get(k))
            place = (now - low) / (high - low) if high > low else 0.5  # how far up its own year; midway with no season
            # Give the chance itself some weight even at the year's low.
            score = (place + 0.1) * now
            groups['(catch)' in name or LIFE.get(drawing) == 'fish'].append(((score, now), row(
                name.removesuffix(' (catch)'), icon=drawing if drawing in LIFE else 'sparkles',
                season={'now': number(now, 2), 'low': low, 'high': high, 'text': percent(now), 'least': percent(low),
                        'most': percent(high), 'trend': trend}, **({'note': about} if about else {}))))
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            wrong += 1
    rows = []
    for fish, title, few, most in ((False, 'Wildlife', 3, 12), (True, 'Seasonal catch chances', 2, 7)):
        found = [r for _, r in sorted(groups[fish], key=lambda g: g[0], reverse=True)[:most]]
        if found:
            rows.append(row(title, 'dim', columns=['low', 'range', 'high', 'now'],
                            detail="monthly est./hour · check rules" if fish else "rough sighting chance per hour"))
            rows += found[:few] + [r | {'spare': True} for r in found[few:]]
    return rows, wrong


def beach_card(cache, place, station, weather, creatures=(), faces=None, now=None, get=fetch, depth=None, marine_zone=None):
    """The beach now as one picture ("scene"), then where the tide is heading and what is worth looking out for. Each
    source fills its part of the scene, and one that fails leaves that part out and is named."""
    now = now or time.time()
    when = dt.datetime.fromtimestamp(now).astimezone()
    scene, events, missing, old = {}, [], [], []
    turns, curve = [], []
    facing = None if faces in (None, '') else tried('beach faces', number, faces, 1)
    scene['shore_faces'] = facing  # the view can face the noon sun even when the shore is unknown

    def take(name, answer, use):
        """Only use current readings while both the model and the cache are fresh."""
        data, age = answer or (None, 0)
        if data is None:
            missing.append(name)
            return None
        at = data['current'].get('time') if has('current', dict)(data) else None
        if isinstance(at, (int, float)) and 0 <= at < now - 7200:
            old.append(f'{name} as of {clock(at)}')
            return None
        if not 0 <= age <= 3600:
            old.append(f'{name} {ago(age)}' if age > 0 else name)
            return None
        found = tried(name, use, data)
        if found is None or found == {} and name != 'waves':  # waves have their own notice below
            missing.append(name)
        return found

    queries = {'alerts': f"point={place['lat']},{place['lon']}"} if place else {}
    if marine_zone:
        if isinstance(marine_zone, str) and re.fullmatch('[A-Z]{3}[0-9]{3}', marine_zone):
            queries['marine alerts'] = f'zone={marine_zone}'
        else:
            events.append(row('the marine zone cannot be read', 'warn'))
    checked = set()
    if queries:
        alerts = {'features': []}
        for name, query in queries.items():
            url = f'https://api.weather.gov/alerts/active?{query}'
            answer = tried(name, cached, cache, name, url, 300, has('features', list), get)
            if answer and answer[0]:  # an old one still warns
                alerts['features'].extend(answer[0]['features'])
                if 0 <= answer[1] < 300:
                    checked.add(name)
        warnings = tried('alerts', alert_rows, alerts)
        if warnings is None or ('alerts' in queries and 'alerts' not in checked):
            missing.append('alerts')
        events += warnings or []
    inland = False
    if place:
        scene.update(take('weather', weather, air_now) or {})
        sea = tried('waves', waves, cache, place, get)
        # inland the marine model answers with nulls alone: no sea, which is no failure
        inland = sea and sea[0] and empty_current(sea[0])
        if not inland or station or 'marine alerts' in queries:
            water = take('waves', sea, lambda data: sea_now(data, tried('wave depth', finite, depth or 3) or 3))
            scene.update(water or {})
            if water is not None and 'waves' not in water:
                events.append(row('Waves unavailable', 'warn'))
        if 'water_c' in scene and (year := tried('water year', water_year, cache, place, now, scene['water_c'], get)):
            scene['water'] = year
        sky = tried('sky', load, 'sky')
        if sky:
            scene.update(tried('sky', sky_now, sky, place, now, facing) or {})
            events += tried('sky', sky_events, sky, place, now) or []
    if wind := scene.get('wind'):
        buggy = wind.pop('buggy', False)
        wind['text'] = ', '.join(filter(None, [wind['text'], wind.pop('gusts')]))
        if facing is not None and 'from' in wind:
            toward = (wind['from'] - facing) % 360 - 180  # where it blows, as a bearing: 0 straight out to sea
            out = math.cos(math.radians(toward))  # out to sea: it comes from behind the beach
            wind['toward'] = toward
            if out > 0.26 and buggy:  # off the land, which brings the biting insects
                wind['bugs'] = True
                wind['text'] += ' \u00b7 bugs likely'
    if station:
        turns, curve, late = tried('tides', tides, cache, station, when, get) or ([], [], 0)
        if late > 3600 or late < 0:
            old.append('tides')
        scene.update(tried('tides', tide_now, turns, curve, now) or {})
        if 'waterline' in scene:
            events.append(row(f"Tide {scene['waterline']['height']:.1f} ft · turns unavailable", 'warn'))
        elif 'tide' not in scene:
            missing.append('tides')
        elif name := tried('tide station', station_name, cache, station, get):
            scene['tide']['station'] = name
        events += tried('tides', tide_events, turns, now) or []
    life, wrong = animals(creatures, when)
    # the picture has each that is more than a lucky sight, the likeliest first
    scene['life'] = sorted(({'icon': r['icon'], 'chance': r['season']['now']} for r in life
                            if 'season' in r and r['season']['now'] >= 5),
                           key=lambda one: -one['chance'])
    # alerts, then what is wrong with the card, then the rest: a short screen cuts the last rows
    rows = [r for r in events if 'color' in r]
    if 'marine alerts' not in checked and (not inland or station or marine_zone or facing is not None):
        rows.append(row('Marine alerts not checked', 'dim'))
    if old:
        rows.append(row(f"out of date: {', '.join(old)}", 'warn'))
    if missing:
        rows.append(row(f"no answer: {', '.join(missing)}", 'warn'))
    if station and 'tide' not in scene and 'waterline' not in scene:
        rows.append(row('the waterline is not known, only drawn', 'dim'))
    if facing is None and faces not in (None, ''):
        rows.append(row('the way the beach faces cannot be read', 'warn'))
    if wrong:
        rows.append(row(f'{wrong} of the beach animals cannot be read', 'warn'))
    rows.sort(key=lambda r: {'bad': 0, 'warn': 1}.get(r['color'], 2))  # no dim note ahead of a warning
    rows += tried('tides', tide_row, turns, curve, now) or []
    rows += [r for r in events if 'color' not in r] + life
    name = (place or {}).get('name')
    return {'title': name if isinstance(name, str) and name.strip() else 'Beach', 'scene': scene, 'rows': rows}


def left(seconds):
    """Time left, rounded down."""
    seconds = max(int(seconds), 0)
    if seconds >= 36 * 3600:
        return f'{seconds // 86400}d'
    return f'{seconds // 3600}h' if seconds >= 3600 else f'{seconds // 60}m'


def load(name, path=None):
    """A module installed beside this one, such as sky.py."""
    spec = importlib.util.spec_from_file_location(name, path or Path(__file__).with_name(f'{name}.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def token_row(account, now):
    """delegate's own summary of one subscription: meter, tick, level and reset times. The analysis is delegate's."""
    name, told = account.get('target', '?'), account.get('summary') or {}
    if told.get('state') != 'ok' or told.get('left') is None:
        return row(name, 'dim', note='?')
    share = number(told['left'], 3)
    extra = {'target': number(told['target'], 3)} if told.get('target') is not None else {}
    times = [{'text': left(r['at'] - now), 'binds': bool(r.get('binds'))} for r in told.get('resets') or [] if r['at'] > now]
    if times:
        extra['times'] = times
    level = told.get('level')
    if share > 0 and (told.get('blocked') or level == 'blocked'):
        extra['blocked'] = True
    return row(name, level if level in ('good', 'warn', 'low', 'bad') else 'dim',
               note=f"{share * 100:.0f}%{', old' if told.get('stale') else ''}", left=share, **extra)


def total_row(total):
    """The line for all of them together, as delegate counts it."""
    try:
        have = number(total['left'], 3)
        extra = {'target': number(total['target'], 3)} if total.get('target') is not None else {}
        return row('All together', note=f'{have * 100:.0f}%', left=have, **extra)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def tokens_card(report, now=None):
    """Show delegate's pacing and reset times for each subscription."""
    if not report:
        return {'title': 'Tokens', 'rows': [row('tk gave no answer', 'warn')]}
    now = now or time.time()
    accounts = report.get('accounts', [])
    # logged out first: a short screen cuts the last rows
    # delegate's own reason up to its remedy: "logged out", "not set up"
    rows = [row(f"{entry.get('target', '?')}  {re.split(r'[:(]', str(entry.get('why') or ''))[0].strip() or 'logged out'}", 'warn')
            for entry in report.get('unauthenticated') or []]
    subscriptions = []
    for account in accounts:
        try:
            subscriptions.append(token_row(account, now))
        except (KeyError, TypeError, ValueError, OverflowError):  # a figure that is none: that account alone
            subscriptions.append(row(account.get('target', '?'), 'dim', note='?'))
    total = total_row(report.get('total'))
    if total:
        rows.append(total)
        legend = report.get('legend') or {}
        if legend.get('marker') and legend.get('levels'):
            rows.append(row('', legend=[['tick', legend['marker']], *legend['levels'],
                                        ['', 'times: to each reset; bright is the limit that counts']]))
    rows.extend(subscriptions)
    # a red meter does not say how much: the heading does, in tk's words
    lost = [f"{a.get('target', '?')}: {a['pacing']['detail']}" for a in accounts
            if (a.get('pacing') or {}).get('level') == 'bad' and a['pacing'].get('detail')]
    said = {'detail': lost[0]} if lost else {}
    return {'title': 'Tokens', 'rows': rows or [row('no subscriptions', 'dim')], **said}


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
    whole = whole[:1].upper() + whole[1:]
    return whole + '\u2026' if cut or len(whole) != len(text.rstrip()) else whole


def todo_card(cache, now=None):
    """What is waiting on the owner, by what each step needs of them, from the two files owner-todo writes: owner-count
    ("N <epoch> U", U: checks that could not tell) and owner-steps (name, needs, command and what it is,
    tab-separated)."""
    title = 'Waiting on you'
    try:
        count, at, unknown = map(int, (cache / 'owner-count').read_text().split()[:3])
    except (OSError, ValueError):
        return {'title': title, 'column': 2, 'rows': [row('no count yet: make owner-todo', 'warn')]}
    try:
        lines = (cache / 'owner-steps').read_text(errors='replace').split('\n')
    except OSError:
        lines = []
    fields = (line.split('\t') for line in lines)
    steps = [step for step in fields if len(step) == 4]
    names = Counter(name.partition(' [')[0] for name, *_ in steps)
    groups = {label: [] for _, label, _ in NEEDS}
    for name, needs, _, what in steps:
        short, _, who = name.partition(' [')
        if names[short] > 1 and who:  # keep the account visible when a long step name is cut
            short = f'[{who} {short}'
        note = clause(what)
        label = next(label for words, label, _ in NEEDS if re.search(words, needs, re.I))
        groups[label].append(row(brief(note), 'dim' if note.startswith('NOT READY') else None, name=short))
    rows = []
    for _, label, symbol in NEEDS:
        steps = sorted(groups[label], key=lambda r: 'color' in r)  # not ready last, else in the order to run them
        if not steps:
            continue
        steps[0].update(lead=f'{label}  {len(steps)}', icon=symbol, gap=10 if rows else 4)
        rows += steps
    if not rows:  # a count with no steps to show is not 'nothing', and neither is a check that could not tell
        rows = [row(f'{count} left: make owner-todo', 'warn') if count else
                row('nothing found, but not every check ran', 'dim') if unknown else row('nothing', 'good')]
    rows = stale((now or time.time()) - at, 6 * 3600) + rows
    return {'title': f'{title}  {count}' if count else title, 'column': 2, 'rows': rows,
            **({'detail': f'{unknown} could not be checked', 'color': 'warn'} if unknown else {})}


def joined(lines, first):
    """A text that starts a line, with the lines it wraps onto."""
    parts = [first.strip()]
    for more in lines:
        if BLOCK.match(more):
            break
        parts.append(more.strip())
    return ' '.join(parts)


def standing(lines):
    """What the first Standing: line says; None without one."""
    return next((joined(lines[i + 1:], found[1]) for i, line in enumerate(lines) if (found := STANDING.match(line))), None)


def doing(lines):
    """What a handoff says is being done now: its Now: or Next: line, else the first open point under such a heading, else
    the last one under an update's; without the time it was written. None when it says none of this."""
    topic, points = None, {'now': [], 'update': []}
    for i, line in enumerate(lines):
        if found := re.match(r'(?:[-*] )?(?:Now|Next):[ \t]*(\S.*)', line):
            return joined(lines[i + 1:], found[1])
        if found := re.match(r'#+ +(?:(now|next|in flight|current)|(update))?', line, re.I):
            topic = 'now' if found[1] else 'update' if found[2] else None
        elif topic and (found := re.match(r'(?:[-*]|\d+[.)]) +(\S.*)', line)):
            text = joined(lines[i + 1:], re.sub(r'^(?:\d{4}-\d\d-\d\d )?~?\d?\d:\w\w:? ', '', found[1]))
            if not re.search(r'\b(?:done|merged|closed|finished)\b', clause(text), re.I):
                points[topic].append(text)
    return points['now'][0] if points['now'] else points['update'][-1] if points['update'] else None


def session(name):
    """A session's name as its handoff's file and owner-todo's list both have it."""
    return re.sub(r'[\W_]+', '', name).lower()


def agents_card(handoffs, cache=None, now=None):
    """Named sessions with a handoff written in the last 12 hours, newest first: what each is doing now, what for, and how
    many of its steps wait on the owner."""
    now = now or time.time()
    try:
        queued = re.findall(r'^[^\t]* \[(.*)\]\t', (cache / 'owner-steps').read_text(errors='replace'), re.M) if cache else []
    except OSError:
        queued = []
    queued, found = [session(name) for name in queued], []
    for path in handoffs.glob('named-*.md'):
        try:
            age = now - path.stat().st_mtime
            done = path.with_suffix('.done')
            if age > 12 * 3600 or (done.exists() and done.stat().st_mtime >= path.stat().st_mtime):
                continue
            lines = path.read_text(errors='replace').replace('**', '').replace('`', '').splitlines()
        except OSError:
            continue
        name = path.stem[len('named-'):].rsplit('-', 1)[0]
        task, goal, steps = doing(lines), standing(lines), queued.count(session(name))
        body = [row(brief(clause(text)), color) for text, color in ((task, None), (goal, 'dim' if task else None)) if text]
        if steps:
            body.append(row(f"{steps} step{'s' if steps > 1 else ''} waiting on you", 'warn'))
        found.append((age, row(name.replace('_s_', "'s ").replace('_', ' ').strip(),
                               detail=f'{left(age)} ago' if age >= 60 else 'now',
                               body=body or [row('Its notes do not say what it is doing', 'dim')])))
    rows = [r for _, r in sorted(found, key=lambda pair: pair[0])]
    return {'title': 'Agents', 'column': 3, 'rows': rows or [row('no notes from any in the last 12 h', 'dim')]}


EVENTS = 3  # shown per day of the calendar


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
        more = len(rows) - EVENTS
        return rows if more <= 0 else rows[:EVENTS] + [row(f'+{more} more', 'dim')]

    rows = few(first) or [row('nothing more today' if second else 'nothing today or tomorrow', 'dim')]
    if second:
        rows += [row('Tomorrow', 'dim')] + few(second)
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


def tidy(value):
    """The same, every string in it cleaned."""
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
    cards, weather, forecasts = [], None, []
    place = tried('location', located, place)
    unread = place is None
    if place:
        weather = tried('Weather', forecast, cache, place)
    if place or station or config.get('marine_zone'):
        cards.append(guarded('Beach', beach_card, cache, place, station, weather, config.get('beach_animals') or [],
                             config.get('beach_faces'), None, fetch, config.get('wave_depth'), config.get('marine_zone')))
        if unread:  # else its weather and alerts would be gone without a word
            cards[-1]['rows'].insert(0, row('the location cannot be read', 'warn'))
    if config.get('calendar') is True:
        app = home / '.local/share/laptop-setup/widgets/DesktopCalendar.app'
        cards.append(guarded('Calendar', calendar_card, cache, app))
    local = home / '.local/bin'
    if place:
        forecasts = [guarded('Forecast', weather_card, *(weather or (None, 0))) | {'column': 3}]
    elif unread:
        forecasts = [{'title': 'Forecast', 'column': 3, 'rows': [row('the location cannot be read', 'warn')]}]
    fresh = weather and weather[0] and 0 <= weather[1] <= 6 * 3600  # older hours would be read as today's
    if fresh and forecasts and cards and cards[0].get('scene') is not None:
        tried('tide and weather', unite, cards[0], forecasts[0], weather[0].get('hourly') or {}, place)
    cards.append(guarded('Waiting on you', todo_card, home / '.cache/laptop-setup'))
    cards.append(guarded('Agents', agents_card, home / '.local/state/agent-handoff', home / '.cache/laptop-setup'))
    cards.append(guarded('Tokens', tokens_card, run_json([str(local / 'delegate'), 'tokens', '--json'])) | {'column': 3})
    cards += forecasts
    return tidy({'generated': time.time(), 'cards': cards})


def main(argv):
    os.umask(0o077)  # what it writes can name events and agents
    try:
        config = json.loads(Path(argv[1]).read_text())
    except FileNotFoundError:
        return  # disabled while the viewer was starting us
    except (OSError, ValueError):
        config = None
    out = Path(argv[2])
    cache = out.parent / 'cache'
    cache.mkdir(parents=True, exist_ok=True)
    valid = isinstance(config, dict)
    result = collect(config if valid else {}, cache, Path.home())
    if not valid:
        result['cards'].insert(0, {'title': 'Widgets', 'rows': [row('the config cannot be read', 'warn')]})
    temp = out.with_name(f'{out.name}.{os.getpid()}')
    temp.write_text(json.dumps(result))
    temp.replace(out)


if __name__ == '__main__':
    main(sys.argv)
