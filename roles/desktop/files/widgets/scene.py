"""The board collect.py writes, drawn as SVG: three columns as on the Mac (the beach, what waits on the owner, the
agents with their tokens and the forecast).

render(board, width, height, scale) -> str. Sizes are logical pixels; the caller scales the picture, so scale changes
nothing here. What does not fit a column is left out, and the column says how much.
"""
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from math import atan2, cos, degrees, hypot, isfinite, pi, radians, sin, sqrt
from sys import float_info
from xml.sax.saxutils import escape, quoteattr

PLAIN, DIM, TRACK, CARD, SEA = '#cdd6f4', '#a6adc8', '#45475a', '#181825', '#74c7ec'
COLORS = {'dim': '#9399b2', 'good': '#a6e3a1', 'warn': '#f9e2af', 'bad': '#f38ba8', 'low': '#cba6f7'}
PAD, GAP, LINE = 14, 14, 20
FONT = 'DejaVu Sans'
DATUM = 'Predicted ft MLLW'


def sequence(value):
    return value if isinstance(value, (list, tuple)) else ()


def number(value, limit=1e12):
    # A generous bound on readings (including Unix seconds) keeps intermediate geometry finite.
    return type(value) in (int, float) and abs(value) <= limit


def words(value):
    # An event or agent name may contain characters XML cannot represent.
    if not isinstance(value, str):
        return ''
    text = ' '.join(value.split())
    return ''.join(c for c in text if ' ' <= c < '\ud800' or '\udfff' < c < '\ufffe' or c > '\uffff').strip()


def reading(data, text='', numbers='', flags='', required=''):
    """Keep only the usable fields of one reading. Nulls and wrong types count as missing."""
    if not isinstance(data, dict):
        return {}
    found = {k: s for k in text.split() if (s := words(data.get(k)))}
    found.update((k, data[k]) for k in numbers.split() if number(data.get(k)))
    found.update((k, data[k]) for k in flags.split() if isinstance(data.get(k), bool))
    return found if all(k in found for k in required.split()) else {}


def tracks(runs, *, timed=False):
    for run in sequence(runs):
        points = []
        for p in sequence(run):
            valid = len(sequence(p)) >= 2 and number(p[0]) and number(p[1])
            if not valid or (timed and points and p[0] <= points[-1][0]):
                if len(points) >= 2:
                    yield points
                points = []
            if valid:
                points.append(p[:2])
        if len(points) >= 2:
            yield points


def countdown(seconds):
    minutes = int(seconds) // 60
    return f'{minutes // 60}h {minutes % 60:02}m' if minutes >= 60 else f'{minutes}m'


def read_scene(data, now):
    if not isinstance(data, dict):
        return None
    scene = reading(data, numbers='water_c shore_faces')
    scene['month'] = date.fromtimestamp(now).month
    scene['air'] = reading(data.get('air'), 'text detail kind', 'cloud', 'heavy')
    scene['wind'] = reading(data.get('wind'), 'text', 'speed toward', 'bugs')
    scene['waves'] = reading(data.get('waves'), 'text every depth length far', 'height period offshore depth_ft')
    scene['water'] = reading(data.get('water'), 'text least most', 'now low high trend',
                             required='text least most now low high trend')
    scene['life'] = [reading(one, 'icon', 'chance', required='icon chance') for one in sequence(data.get('life'))]
    for name in ('sun', 'moon'):
        raw = data.get(name)
        body = reading(raw, 'text', 'up bearing rise lit limb at', 'below', 'up bearing below')
        if body:
            if 'at' in body and body['at'] <= now:
                body.pop('text', None)
            elif 'at' in body:
                body['text'] = f"{name}{'rise' if body['below'] else 'set'} {countdown(body['at'] - now)}"
            for key in ('past', 'ahead'):
                body[key] = list(tracks(raw.get(key)))
            scene[name] = body
    tide = reading(data.get('tide') or data.get('waterline'), 'level until togo station top bottom',
                   'height low high from to at', 'rising estimated')
    if not {'low', 'high'} <= tide.keys() or tide['high'] < tide['low']:
        for key in ('low', 'high', 'height'):
            tide.pop(key, None)  # keep text readings without a usable scale
    if not {'height', 'from', 'rising', 'top', 'bottom', 'until', 'togo', 'level'} <= tide.keys():
        tide.pop('to', None)
    if 'at' in tide and tide['at'] <= now:
        for key in ('to', 'until', 'togo'):
            tide.pop(key, None)
    elif 'at' in tide and 'rising' in tide:
        tide['until'] = f"{'high' if tide['rising'] else 'low'} water in {countdown(tide['at'] - now)}"
    scene['tide'] = tide
    return scene


def read_chart(data, now):
    if not isinstance(data, dict) or data.get('kind') not in ('sea', 'heat'):
        return None
    if not all(isinstance(data.get(k), (list, tuple)) for k in ('runs', 'marks')):
        return None
    bounds = [data.get(k) for k in ('start', 'end', 'low', 'high')]
    if not all(number(v, float_info.max) for v in bounds):
        return None
    start, end, low, high = map(float, bounds)
    if end <= start or high < low or not isfinite(end - start) or not isfinite(high - low):
        return None
    sea = data['kind'] == 'sea'
    every = list(tracks(data['runs'], timed=True))
    runs = [run for run in every if run[0][0] < end and run[-1][0] > start]
    # The height now by collect.level()'s rule, from the samples as sent: drawing clips them.
    spot = None
    if now is not None and start <= now <= end:
        exact = {p[0]: p[1] for run in sequence(data['runs']) for p in sequence(run)
                 if len(sequence(p)) >= 2 and number(p[0]) and number(p[1])}
        spot = next((a[1] + (b[1] - a[1]) * ((now - a[0]) / (b[0] - a[0]))
                     for run in every for a, b in zip(run, run[1:]) if a[0] <= now < b[0]), exact.get(now))
    marks, hours, sun = [], [], []
    for raw in data['marks']:
        mark = reading(raw, 'text detail', 'at value', required='at text value')
        if mark and start <= mark['at'] <= end and (not sea or mark['at'] >= now):
            marks.append(mark)
    if sea:
        for raw in sequence(data.get('hours')):
            hour = reading(raw, 'temp icon mph gust shore', 'at from rain', 'fog low_vis thunder', 'at')
            if not any(hour.get(k) for k in ('temp', 'gust', 'fog', 'low_vis', 'thunder')):
                continue
            if start <= hour['at'] <= end:
                try:
                    hour['when'] = datetime.fromtimestamp(hour['at'])
                except (OverflowError, OSError, ValueError):
                    continue
                hours.append(hour)
        for crossing in sequence(data.get('sun')):
            if len(sequence(crossing)) == 3:
                at, rises, caption = crossing
                if number(at) and start <= at <= end and rises in (0, 1) and (text := words(caption)):
                    sun.append((at, rises, text))
    if runs or marks or hours or sun or (sea and spot is not None):
        return dict(kind=data['kind'], start=start, end=end, low=low, high=high, runs=runs, marks=marks,
                    hours=hours, sun=sorted(sun), spot=spot)


def read_rows(rows, now):
    result = []
    for raw in sequence(rows):
        if not isinstance(raw, dict):
            continue
        row = reading(raw, 'name text detail note lead color', 'left target', 'spare')
        if 'lead' in row:
            lead = row['lead']
            row['lead'] = 'in person' if lead.startswith('in person') else lead.split()[0].rstrip(',')
        if raw.get('chart') is not None:
            row['chart'] = read_chart(raw['chart'], now)
            if not row['chart'] and row.get('color') not in ('warn', 'bad'):
                continue  # drop the chart's caption too, but never lose an alert
        columns = [words(c) for c in sequence(raw.get('columns'))]
        if len(columns) == 4 and all(columns):
            row['columns'] = columns
        row['season'] = reading(raw.get('season'), 'text least most', 'now low high trend',
                                required='text least most now low high')
        row['days'] = [day for d in sequence(raw.get('days'))
                       if (day := reading(d, 'name icon', 'low high', required='name low high'))]
        row['body'] = read_rows(raw.get('body'), now)
        if 'left' in row or any(row.get(k) for k in 'name text detail note lead chart season days body'.split()):
            result.append(row)
    return result


def read_board(board, now):
    board = board if isinstance(board, dict) else {}
    cards = []
    for raw in sequence(board.get('cards')):
        if not isinstance(raw, dict):
            continue
        card = reading(raw, 'title detail color')
        card['rows'] = read_rows(raw.get('rows'), now)
        card['scene'] = read_scene(raw.get('scene'), now)
        if not (card['scene'] or {}).get('tide'):
            for row in card['rows']:
                if (row.get('chart') or {}).get('kind') == 'sea':
                    row['chart']['datum'] = True
        card['column'] = raw.get('column') if raw.get('column') in (2, 3) else 1
        if card.get('title') or card.get('detail') or card['rows'] or card['scene']:
            cards.append(card)
    if not cards:
        cards.append(dict(title='No data', rows=[], column=1))
    generated = board.get('generated')
    if number(generated) and 0 <= generated < now - 300:
        since = f'since {datetime.fromtimestamp(generated):%a %H:%M}' if generated else 'nothing read yet'
        cards.insert(0, dict(title='Not updated', column=1, rows=[dict(text=f'{since}: see the log', color='bad')]))
    return cards


def fit(text, size, width):
    """The text on one line in width, cut with an ellipsis; an estimate, as there is no font to measure with."""
    room = max(int(width / (size * 0.6)), 0)
    text = ' '.join(text.split())
    if len(text) <= room:
        return text
    return text[:room - 1] + '…' if room > 1 else ''


def label(x, y, text, width, size=13, color=PLAIN, end=False, bold=False):
    """text with its baseline at y; end: it ends at x instead of starting there."""
    shown = fit(text, size, width)
    if not shown:
        return ''
    shown = escape(shown)
    extra = (' text-anchor="end"' if end else '') + (' font-weight="bold"' if bold else '')
    return f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{color}"{extra}>{shown}</text>'


def box(x, y, width, height, fill, radius=0):
    return (f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(width, 0):.1f}" height="{max(height, 0):.1f}" rx="{radius}" '
            f'fill="{fill}"/>')


def line(points, color, width=1.5, dash=''):
    path = ' '.join(f'{x:.1f},{y:.1f}' for x, y in points)
    dashed = f' stroke-dasharray="{dash}"' if dash else ''
    return f'<polyline points="{path}" fill="none" stroke="{color}" stroke-width="{width}"{dashed}/>'


def dot(x, y, radius, color):
    return f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{radius}" fill="{color}"/>'


def sky_icon(name, x, y):
    """The collector's weather symbols in a 15 px square."""
    parts = name.split('.')
    out = [f'<g data-icon={quoteattr(name)} transform="translate({x:.1f} {y:.1f})">']
    if 'sun' in parts:
        out.append(dot(8, 6, 5, '#f9e2af'))
    if 'moon' in parts:
        out.append(path('M10 1A6 6 0 1 0 14 10A7 7 0 0 1 10 1', PLAIN))
    if 'cloud' in parts:
        out.append(path('M4 11a3 3 0 1 1 0-6a4 4 0 0 1 8 1a2.5 2.5 0 0 1 0 5Z', DIM))
    if 'bolt' in parts:
        out.append(path('M7 6L5 11H8L7 15L12 9H9L11 6Z', '#f9e2af'))
    elif 'fog' in parts:
        out.append(path('M1 13H14M4 15H12', stroke=DIM))
    elif 'snow' in parts or 'sleet' in parts:
        out.extend(dot(i, 13, 1, PLAIN) for i in (4, 8, 12))
    elif any('rain' in part or part == 'drizzle' for part in parts):
        out.append(path('M5 12l-2 3M9 12l-2 3M13 12l-2 3', stroke=SEA, width=1.5))
    return ''.join(out) + '</g>'


def forecast_extra(data):
    hours = data['hours']
    legend = any('mph' in h or 'gust' in h or h.get('shore') in ('on', 'off') for h in hours)
    third = any('gust' in h or h.get('fog') or h.get('low_vis') for h in hours)
    return (13 if legend else 0) + (13 if third else 0)


def forecast(data, x, y, width, along, now=None):
    """Weather above the tide, rain and night within it, local time below."""
    hours, sun = data['hours'], data['sun']
    water, sand, foot = '#8fc7d8', '#cbb08e', y + 90
    out, taken = [], []

    def clock(at, text, color):
        wide = min(7 * len(text) + 2, width)
        left = clamp(along(at) - wide / 2, x, x + width - wide)
        slot = (left, foot, wide, 14)
        if free(slot, taken, -4):
            taken.append(slot)
            out.append(label(left, foot + 12, text, wide, 10, color))

    dark = x if sun and sun[0][1] else None
    for at, rises, _ in sun:
        if dark is not None and rises:
            out.append(box(dark, y + 31, along(at) - dark, 59, '#000', 5))
        dark = None if rises else along(at)
    if dark is not None:
        out.append(box(dark, y + 31, x + width - dark, 59, '#000', 5))
    if out:
        out = ['<g class="night" opacity=".22">', *out, '</g>']
    for at, _, text in sun:
        clock(at, text, '#cbbd8e')
    wind, gusts = any('mph' in h for h in hours), any('gust' in h for h in hours)
    shore = any(h.get('shore') in ('on', 'off') for h in hours)
    base = y - forecast_extra(data)
    if wind or gusts or shore:
        parts = [name for name, on in (('wind', wind), ('gust', gusts)) if on]
        units = ('N↑ · ' if wind else '') + (' / '.join(parts) + ' mph' if parts else '')
        show_shore = shore and len(units) * 6 + (10 if units else 0) + 98 <= width
        if units:
            out.append(label(x, base + 9, units, width - (98 if show_shore else 0), 9, DIM))
        if show_shore:
            out += [label(x + width - 52, base + 9, 'onshore', 46, 9, water, end=True),
                    label(x + width, base + 9, 'offshore', 48, 9, sand, end=True)]
        base += 13
    columns, warnings = [], []
    for hour in hours:
        at, when = hour['at'], hour['when']
        px = along(at)
        if when.hour % 6 == 0:
            clock(at, f'{when.hour}h' if when.hour else when.strftime('%a'), DIM)
        if hour.get('rain', 0) >= .3:
            rain = 16 * clamp(hour['rain'])
            bar = box(clamp(px - 2, x, x + width - 4), y + 75 - rain, 4, rain, water)
            out.append('<g class="rain" opacity=".3">' + bar + '</g>')
        temp = hour.get('temp', '')
        # Share the gust line. Leave space to the right of the warning for three digits and a "+".
        warning, size, offset = '', 10, -1
        if hour.get('fog'):
            warning, offset = 'Fog', 2
        elif hour.get('low_vis'):
            warning, size, offset = 'Vis↓', 9, 4
        priority = 2 if hour.get('thunder') else 1 if warning else 0
        if now is not None and at < now:
            if not (priority or 'gust' in hour) or (when + timedelta(hours=3 - when.hour % 3)).timestamp() <= now:
                continue
        wide = max(6.5 * len(hour.get('mph', '')), offset + 6.5 * len(hour.get('gust', '')))
        wide = max(wide, 6.5 * len(temp) - (4 if temp.startswith('-') else 0))  # minus and degree are narrower
        if priority:
            warnings.append((px, len(columns), 24 if warning else 14))
        columns.append((priority, px, 18 + wide, warning, hour, temp, size, offset))
    # Pack warnings from the right, leaving room for earlier ones at the left edge.
    placed, right = {}, x + width
    earliest = x + sum(glyph for _, _, glyph in warnings)
    for px, i, glyph in sorted(warnings, reverse=True):
        earliest -= glyph
        left = max(x, clamp(px, earliest, right - glyph))
        placed[i] = left, left + glyph, True
        right = left
    # Fit readings around all warnings, thunder first.
    for want in (2, 1, 0):
        for i, (priority, px, ink, *_) in enumerate(columns):
            if priority != want or ink > width:
                continue
            left = clamp(px, x, x + width - ink)
            right = left + max(36, ink)
            if not any(j != i and left < b and a < right for j, (a, b, _) in placed.items()):
                placed[i] = left, right, False
    for i, (left, _, compact) in sorted(placed.items()):
        _, _, _, warning, hour, temp, size, offset = columns[i]
        if hour.get('thunder'):
            out.append(f'<g class="thunder" transform="translate({left:.1f} {base:.1f})">' +
                       path('M7 1H14L9 7H13L3 16L6 9H2Z', COLORS['warn']) + '</g>')
        elif not compact and 'icon' in hour:
            out.append(sky_icon(hour['icon'], left, base))
        if warning:
            out.append(label(left, base + 39, warning, 24, size, COLORS['warn']))
        if compact:
            continue
        out.append(label(left + 17, base + 12, temp, 26, 10))
        if 'mph' in hour:
            color = {'on': water, 'off': sand}.get(hour.get('shore'), DIM)
            if 'from' in hour and hour['mph'] != '0':
                turn = (hour['from'] + 180) % 360
                out.append(f'<g class="wind" transform="translate({left+7:.1f} {base+22.5:.1f}) rotate({turn:g})">' +
                           path('M0-5L3 4L0 2L-3 4Z', color) + '</g>')
            out.append(label(left + 17, base + 26, hour['mph'], 36, 10, color))
        if 'gust' in hour:
            out.append(label(left + 18 + offset, base + 39, hour['gust'], 26, 10))
    return out


def chart(data, x, y, width, height, now=None):
    """The runs of a chart over its span, with what is marked on it."""
    start, end, low, high = data['start'], data['end'], data['low'], data['high']
    combined = data.get('hours') or data.get('sun')
    if combined:
        extra = forecast_extra(data)
        y += extra
        height -= extra
    top, bottom = (y + 47, y + 75) if combined else (y + 16, y + height - 30)

    def along(at):
        return x + width * clamp((at - start) / (end - start))

    def place(at, value):
        part = clamp((value - low) / (high - low)) if high > low else .5
        return along(at), bottom - (bottom - top) * part

    def sample(at, before, after):
        a, first = before
        b, last = after
        return place(at, first + (last - first) * ((at - a) / (b - a)))

    out = forecast(data, x, y, width, along, now) if combined else []
    for run in data['runs']:
        points = []
        for before, after in zip(run, run[1:]):
            left, right = max(start, before[0]), min(end, after[0])
            if left >= right:
                continue
            if not points:
                points.append(sample(left, before, after))
            points.append(sample(right, before, after))
        if points:
            out.append(line(points, SEA, 2))
    if data['kind'] == 'sea' and data.get('spot') is not None:
        out.append(dot(*place(now, data['spot']), 3, PLAIN))
    if data['kind'] == 'sea' and now is not None and start <= now <= end:
        px = along(now)
        left = px + 3 + 24 > x + width
        out += [path(f'M{px:.1f} {top}V{bottom}', stroke=PLAIN, dash='2 3'),
                label(px - 3 if left else px + 3, y + height - (5 if combined else 2), 'now', 24, 10, end=left)]
    turns = {}
    for mark in data['marks']:
        px, py = place(mark['at'], mark['value'])
        out.append(dot(px, py, 2.5, SEA))
        if data['kind'] == 'heat':
            out += [label(px - 8, py - 6, mark['text'], 30, 11),
                    label(px - 8, y + height - 3, mark.get('detail', ''), 30, 10, DIM)]
        else:
            turns.setdefault(mark['text'].startswith('High'), []).append((px, mark))
    # Separate highs and lows. Push neighbours apart, then back up from the right edge.
    gap = 6
    for high_turn, row in turns.items():
        left, right = x, x + width
        limit = (right - left + gap) / len(row) - gap
        slots = []
        for px, mark in row:
            clock = mark['text'].split()[-1]
            turn = clock if combined else mark['text']
            text = f'{turn} {mark.get("detail", "")}'.strip()
            if len(text) * 6.6 > limit:
                text = turn if len(turn) * 6.6 <= limit else clock
            wide = min(len(text) * 6.6 + 1, limit)
            left = max(px - wide / 2, left)
            slots.append((left, wide, text))
            left += wide + gap
        for left, wide, text in reversed(slots):
            left = min(left, right - wide)
            out.append(label(left, top - 6 if high_turn else bottom + 14, text, wide, 11, DIM))
            right = left - gap
    return ''.join(out)


@dataclass
class Row:
    svg: str
    height: int
    alert: bool
    tide: bool
    spare: bool
    lead: bool

    def at(self, y):
        return f'<g transform="translate(0 {y})">{self.svg}</g>'


def draw_rows(rows, x, width, now, leads=False):
    indent = leads or any(row.get('lead') for row in rows)
    return [draw_row(row, x, width, now, indent) for row in rows]


def draw_row(row, x, width, now, leads):
    color = COLORS.get(row.get('color'), PLAIN)
    name = row.get('name') or row.get('text', '')
    detail = row.get('detail', '')
    if row.get('name') and row.get('text'):
        detail = f'{row["text"]}  {detail}'.strip()
    lead = row.get('lead', '')
    start = x + (56 if leads else 0)  # one column for every name of a list that has kinds
    right = min(len(detail) * 11 * 0.6, width * 0.55)
    season, columns = row.get('season'), row.get('columns')
    # Leave room for a name beside the range on a full card, stack them on a narrow one.
    inline = width >= 340 and not leads
    left = x + (min(width * .56, 256) if inline else 44)
    edge = left - 44 if season and inline else x + width - right
    base = 14
    out = [label(x, base, lead, 52, 10, DIM), label(start, base, name, edge - start - 8, 13, color),
           label(x + width, base, detail, right, 11, DIM, end=True)]
    y = LINE if name or detail or lead else 0
    if row.get('left') is not None:
        share = clamp(row['left'])
        out += [box(x, y, width, 4, TRACK, 2), box(x, y, width * share, 4, COLORS.get(row.get('color'), SEA), 2)]
        if row.get('target') is not None:
            out.append(box(x + width * clamp(row['target']) - 1, y - 2, 2, 8, PLAIN))
        y += 8
    if columns or season:
        end = x + width - 14
        span = end - 86 - left
        baseline = base if season and inline else y + 11
        if columns:
            least, scale, most, current = columns
            wide = min(len(scale) * 6.6, span)
            out.append(label(left + (span - wide) / 2, baseline, scale, span, 11, DIM))
        elif season['low'] >= season['high']:
            least, most, current = '', '', season['text']
        else:
            least, most, current = season['least'], season['most'], season['text']
            low, high = season['low'], season['high']
            at = clamp((season['now'] - low) / (high - low))
            out += [box(left, baseline - 5, span, 2, TRACK),
                    dot(left + span * at, baseline - 4, 4, COLORS['good'] if at >= .8 else TINT)]
            if 'trend' in season:
                trend = season['trend']
                out.append(label(end + 4, baseline, '↑' if trend > 0 else '↓' if trend < 0 else '−', 10, 11, DIM))
        out += [label(left - 6, baseline, least, 40, 11, DIM, end=True),
                label(left + span + 6, baseline, most, 36, 11, DIM),
                label(end, baseline, current, 40, 11, PLAIN, end=True, bold=True)]
        y = baseline + 6
    if row.get('note'):
        out.append(label(start, y + 11, row['note'], x + width - start, 11, DIM))
        y += 15
    if days := row.get('days'):
        cell = width / len(days)
        across = cell >= 76
        for i, day in enumerate(days):
            dx = x + i * cell if across else x
            if 'icon' in day:
                out.append(sky_icon(day['icon'], dx, y))
            out.append(label(dx + 20, y + 13, day['name'], min(cell - 20, 80) if across else 80))
            temps = f'{day["low"]:.0f}° / {day["high"]:.0f}°'
            if across:
                out.append(label(dx, y + 31, temps, cell - 3, 11, DIM))
            else:
                out.append(label(x + width, y + 13, temps, 100, 11, DIM, end=True))
                y += 18
        if across:
            y += 36
    plot = row.get('chart')
    if plot is not None:
        if plot.get('datum'):  # no current tide reading to carry the datum
            out.append(label(x, y + 11, DATUM, width, 11, DIM))
            y += 16
        height = 124 + forecast_extra(plot) if plot['hours'] or plot['sun'] else 90
        out.append(chart(plot, x, y, width, height, now))
        y += height
    for inner in draw_rows(row.get('body', ()), x + 10, width - 10, now):
        out.append(inner.at(y))
        y += inner.height
    # The missing waterline notice is dim. Dim section headings have a detail beside them.
    alert = row.get('color') in ('warn', 'bad') or (row.get('color') == 'dim' and not detail)
    return Row(''.join(out), y, alert=alert,
               tide=plot is not None and plot.get('kind') == 'sea', spare=bool(row.get('spare')), lead=bool(lead))


def clamp(value, low=0, high=1):
    return min(max(value, low), high)


def ease(value):
    t = clamp(value)
    return t * t * (3 - 2 * t)


def mix(a, b, part):
    t = clamp(part)
    return '#' + ''.join(f'{round(int(a[i:i+2], 16) * (1-t) + int(b[i:i+2], 16) * t):02x}' for i in (1, 3, 5))


def scatter(i, salt):
    """Stable between redraws, with the same seeds as the Mac."""
    return sin(i * 127 + salt * 311) * 43758.5453 % 1


def points(run):
    return 'M' + ' '.join(f'{x:.1f},{y:.1f}' for x, y in run)


def path(d, fill='none', stroke=None, width=1, alpha=1, dash=''):
    pen = f' stroke="{stroke}" stroke-width="{width:.2f}"' if stroke else ''
    if dash:
        pen += f' stroke-dasharray="{dash}"'
    return f'<path d="{d}" fill="{fill}"{pen} opacity="{alpha:.2f}"/>'


def oval(color, x, y, w, h, alpha=1):
    return (f'<ellipse cx="{x:.2f}" cy="{y:.2f}" rx="{w/2:.2f}" ry="{h/2:.2f}" '
            f'fill="{color}" opacity="{alpha:.2f}"/>')


def free(rect, held, dx=0, dy=0):
    x, y, w, h = rect
    return all(x + w - dx <= a or a + c <= x + dx or y + h - dy <= b or b + d <= y + dy for a, b, c, d in held)


INK, PAPER, TINT = '#11111b', '#eff1f5', '#89dceb'


def tide_caption(tide):
    return DATUM + (' · estimated' if tide.get('estimated') else '')


def water_caption(temp):
    return 'Modelled · cold water' if temp <= 15 else 'Modelled water'


class Beach:
    """Local coordinates in the picture, looking out to sea above the cut, from the side below it."""

    def __init__(self, scene, width, height, prefix):
        self.scene, self.w, self.h, self.prefix = scene, width, height, prefix
        self.out, self.held = [], []
        self.k = clamp(width / 420, 1, 1.6)
        self.air, self.wind = scene.get('air', {}), scene.get('wind', {})
        self.faces = scene.get('shore_faces')  # faces alone may be the default view toward the noon sun
        self.cloud, self.kind = clamp(self.air.get('cloud', 1)), self.air.get('kind')
        self.speed, self.toward = self.wind.get('speed', 0), self.wind.get('toward')
        self.across = sin(radians(self.toward or 0))
        self.sun = scene.get('sun', {})
        self.moon = scene.get('moon', {})
        self.up = self.sun.get('up', 20)
        self.light, self.dark = ease((self.up + 10) / 18), ease((-self.up - 4) / 8)
        self.waves = scene.get('waves', {})
        self.assumed_depth = self.waves.get('depth_ft', 0)
        self.depth = min(self.assumed_depth, 40) if self.assumed_depth > 0 else 10
        # The collector's breaking limit applies to both views. Keep the model reading intact.
        self.swell = clamp(self.waves.get('height', 0), 0, .78 * self.depth)
        self.tide = tide = scene.get('tide', {})
        self.span = max(tide.get('high', 7) - tide.get('low', 0), 1)
        self.more = max(height - 424, 0)
        self.horizon = 134 + self.more * .32
        self.cut = self.horizon + 102 + self.more * .36
        self.water = (self.reach(self.tide['height']) if 'height' in self.tide
                      else self.horizon + 62 + self.more * .12)

    def reach(self, feet):
        part = clamp((feet - self.tide['low']) / self.span)
        return self.horizon + 50 + self.more * 0.1 + (22 + self.more * 0.05) * part

    def shade(self, night, day):
        return mix(night, day, self.light)

    def gradient(self, name, a, b, start=1, end=1, *, band=False, radial=False, horizontal=False):
        name = self.prefix + name
        tag = 'radialGradient' if radial else 'linearGradient'
        direction = '' if radial or horizontal else ' x2="0" y2="1"'
        stops = [(0, a, start), (1, b, end)] if not band else [(0, a, 0), (.5, a, start), (1, a, 0)]
        self.out.append(f'<{tag} id="{name}"{direction}>' + ''.join(
            f'<stop offset="{at}" stop-color="{color}" stop-opacity="{alpha:.2f}"/>' for at, color, alpha in stops
        ) + f'</{tag}>')
        return f'url(#{name})'

    def note(self, x, y, text, *, align=0, size=11, bold=False, room=None, color=PAPER):
        """Reserve a label from its top edge. Measurements use fixed-width digits."""
        if not text:
            return
        unit = size * (0.69 if bold else 0.62)
        text = fit(text, unit / 0.6, room or self.w)
        wide = len(text) * unit
        left = clamp(x - align * wide, 4, self.w - 4 - wide)
        self.held.append((left, y, wide, size + 4))
        font = '' if bold or size > 11 else ' font-family="DejaVu Sans Mono"'
        right = align == 1
        words = label(left + wide if right else left, y + size, text, wide + 1, size, color, end=right, bold=bold)
        self.out.append(f'<g{font} stroke="{INK}" stroke-width="2" stroke-opacity=".65" paint-order="stroke">{words}</g>')

    def draw(self, title):
        w, h = self.w, self.h
        horizon, water, cut = self.horizon, self.water, self.cut
        self.out.append(f'<svg width="{w}" height="{h}" overflow="hidden" stroke-linecap="round" stroke-linejoin="round">'
                        f'<clipPath id="{self.prefix}frame">{box(0, 0, w, h+12, "#fff", 12)}</clipPath>'
                        f'<g clip-path="url(#{self.prefix}frame)">')
        self.sky()
        self.sea()
        marks = self.bodies()
        self.sand()
        self.weather()
        self.note(PAD, 13, title, size=14, bold=True, room=w - 140)
        self.note(w - PAD, 9, self.air.get('text'), align=1, size=34, room=118)
        self.note(PAD, 34, self.air.get('detail'), room=w * 0.6)
        if self.wind:
            x, y = (PAD, 51) if self.toward is not None else (50, cut - 19)
            self.note(x, y, self.wind.get('text'), room=w * 0.7)
        self.held.extend((x - r, y - r, 2 * r, 2 * r) for x, y, r, _ in marks)
        compass = 'N NE E SE S SW W NW'.split() if self.faces is not None else []
        for i, name in enumerate(compass):
            bearing = (i * 45 - self.faces + 180) % 360 - 180
            if abs(bearing) <= 86:
                x = w * (0.5 + bearing / 180)
                self.out.append(line([(x, horizon - 2), (x, horizon + 3)], PAPER, 1))
                level = next((horizon + dy for dy in (4, -18, 16, -32)
                              if free((x - 12, horizon + dy, 24, 14), self.held)), horizon + 4)
                self.note(x, level, name, align=0.5)
                self.held.append((x - 12, level, 24, 14))
        for x, y, r, text in marks:
            wide = len(text) * 6.82
            left = clamp(x - wide/2, 8, w-8-wide)
            places = [(left, y-r-17), (left, y+r+3), (x+r+5, y-7), (x-r-5-wide, y-7),
                      (left, y-r-33), (left, y+r+19), (left, y-r-49), (left, y-r-64)]
            # A crowded sky can still have room alongside a reading.
            places.extend((a + width + 5, b) for a, b, width, _ in self.held)
            for a, b in places:
                if 6 <= a <= w - 6 - wide and 4 <= b < water - 15 and free((a, b, wide, 15), self.held, -4):
                    self.note(a, b, text)
                    break
            else:
                self.note(*places[0], text)
        wet, bed = self.measure()
        self.held.append((8, 56, 180, 60))
        self.inhabit({'sky': (8, 56, w-16, horizon-62), 'sea': (8, horizon+17, w-16, water-horizon-19),
                      'edge': (w*.3, water-6, w*.7-8, 26), 'sand': (8, water+12, w-16, cut-water-13),
                      'finds': (w*.27, water+9, w*.68, cut-water-10), 'water': wet}, bed)
        return ''.join(self.out) + '</g></svg>'

    def written(self, x, y):
        return y < 54 and (x < self.w * 0.5 or x > self.w * 0.76)

    def sky(self):
        w, h, k, cloud = self.w, self.horizon, self.k, self.cloud
        add = self.out.append

        def color(night, dusk, day, grey, dark):
            clear = mix(night, dusk, (self.up + 15) / 12) if self.up < -3 else mix(dusk, day, (self.up + 3) / 13)
            return mix(clear, self.shade(dark, grey), cloud * 0.8)

        top, low = '#363a4f', '#5b6078'
        if self.sun:
            top = color('#0f1020', '#2b3566', '#2d68a6', '#586a80', '#181926')
            low = color('#24305a', '#e08e79', '#97c6df', '#98a5b1', '#2f3347')
        add(box(0, 0, w, h, self.gradient('sky', top, low)))
        if self.dark and cloud < 1:
            add('<g class="stars">')
            for i in range(int(60 * k * k)):
                x, y, r = scatter(i, 1) * w, scatter(i, 2) * h, 0.5 + scatter(i, 3) * 0.7
                if not self.written(x, y):
                    add(oval('#f5f5ff', x + r, y + r, 2 * r, 2 * r, self.dark * (1 - cloud) * (0.35 + scatter(i, 4) * 0.6)))
            add('</g>')
        if 'cloud' in self.air and cloud:  # unknown weather is a grey sky, not drawn cloud
            thin = self.gradient('thin', '#fff', '#fff', .05+.13*self.light, band=True, horizontal=True)
            for i in range(int(cloud*9+.5)):
                tall = 3 + 3*scatter(i, 24)
                add(oval(thin, w*scatter(i, 21), h*(.22+.6*scatter(i, 22))+tall/2, (50+90*scatter(i, 23))*k, tall))
            storm = self.kind == 'storm' or self.air.get('heavy')
            lit = self.shade('#3a3c50', '#647084') if storm else self.shade('#52566e', '#f4f6fa')
            base = self.shade('#252638', '#3c4658') if storm else self.shade('#353949', '#aebdca')
            thick = .6 + .2*self.dark
            puff = self.gradient('puff', lit, base, thick, thick*.8)
            spots = [(.66,.42,1.2), (.2,.55,.95), (.42,.68,.85), (.88,.62,1.05), (.06,.78,.9), (.6,.82,.75)]
            for x, y, scale in spots[:int(cloud*6+.5)]:
                add(f'<g transform="translate({w*x} {h*y}) scale({scale*k})">' +
                    path('M-29 0A9 9 0 0 1-21-9A13 13 0 0 1 4-12A11 11 0 0 1 19-7A8 8 0 0 1 20 9H-24Q-29 9-29 4Z', puff) + '</g>')
        if self.kind == 'storm':
            add(f'<g class="bolt" transform="translate({w*.58} {h-62})">' +
                path('M19 4L5 22H14L10 36L25 16H16Z', '#ffcc33') + '</g>')

    def weather(self):
        add = self.out.append
        if self.kind in ('rain', 'storm', 'snow'):
            snow = self.kind == 'snow'
            add(f'<g class="{"snow" if snow else "rain"}" opacity="{.8 if snow else .5}">')
            for i in range(120 if self.air.get('heavy') else 55):
                x, y = scatter(i, 5) * self.w, scatter(i, 6) * (self.cut - 34)
                if not self.written(x, y):
                    add(dot(x+1.3, y+1.3, 1.3, '#fff') if snow else
                        line([(x, y), (x+self.across*min(self.speed, 40)*.35, y+10)], '#bfe3f5', 1))
            add('</g>')
        if self.kind == 'fog':
            fog = self.gradient('fog', self.shade('#9399b2', '#e6ebf0'), None, 0.6, band=True)
            for dy in (-70, -28, 14):
                add(box(0, self.horizon + dy, self.w, 84, fog))

    def bodies(self):
        w, h, k, add = self.w, self.horizon, self.k, self.out.append
        bodies = [item for item in [(self.sun, '#ffe0a0', False), (self.moon, '#dfe3f5', True)] if item[0]]
        marks, reflections = [], []

        def place(bearing, up):
            return w * (0.5 + bearing / 180), h - up * (h - 66) / 80

        add(f'<svg width="{w}" height="{h}" overflow="hidden">')
        for body, color, moon in bodies:
            for key, alpha, pen, dash in [('past', 0.22, 1, ''), ('ahead', 0.35 if body['below'] else 0.7, 1.3, '.5 4.5')]:
                for run in body.get(key, ()):
                    add(path(points(place(*p) for p in run), 'none', color, pen, alpha, dash))
        add('</svg>')
        for body, color, moon in sorted(bodies, key=lambda item: item[0]['below']):
            below = body['below']
            bearing = body.get('rise') if below else body['bearing']
            if bearing is None:
                continue
            behind, side = abs(bearing) > 90, -1 if bearing < 0 else 1
            show_behind = behind and self.faces is not None
            x, y = place(bearing, 0 if below else body['up'])
            margin = 12 if below else 22 if behind else 14
            x, y = clamp(x, margin, w - margin), clamp(y, 60, h)
            for a, b, _, _ in marks:
                if hypot(a - x, b - y) < (14 if below else 26) and (below or behind):
                    x = a - side * 16 if below else x - side * 28
            lit = clamp(body.get('lit', 1)) if moon else 1
            illuminated = lit >= .02  # thinner crescents are too small to resolve
            phase = f'{lit:.0%} lit' if moon and below and 'lit' in body else ''
            caption = ', '.join(filter(None, (body.get('text'), phase, 'behind you' if show_behind else '')))
            alpha = 1 if not behind else 0.5 if below else 0.45
            if not below:
                add(f'<svg width="{w}" height="{h}" overflow="hidden">')
            add(f'<g transform="translate({x} {y})" opacity="{alpha}">')
            if moon and not below:
                r = 9 * k
                shadow = r * (1 - 2 * lit)
                add(f'<g transform="rotate({body.get("limb", 90)-90:g})">')
                add(oval('#6c7086', 0, 0, 2 * r, 2 * r, 0.45))
                if illuminated:
                    add(path(f'M0 {-r}A{r} {r} 0 0 1 0 {r}A{abs(shadow)} {r} 0 0 {int(shadow<0)} 0 {-r}', '#f5e9cf'))
                add(f'<circle r="{r}" fill="none" stroke="#f5e9cf" stroke-opacity=".4"/></g>')
            elif below or 'cloud' not in self.air:
                add(f'<circle r="4" fill="none" stroke="{color}" stroke-width="1.5"/>')
            else:
                sunlight = mix('#ffb27a', '#ffe9a8', self.up / 18)
                bright = 1 - self.cloud * 0.4
                add(dot(0, 0, 38 * k, self.gradient('glow', sunlight, sunlight, 0.5 * bright, 0, radial=True)))
                add(oval(sunlight, 0, 0, 18 * k, 18 * k, bright))
            if show_behind and not below:
                add(line([(side * 13, -5), (side * 17, 0), (side * 13, 5)], color, 1.6))
            add('</g>' if below else '</g></svg>')
            r = 6 if below else 12 * k
            marks.append((x, y, r, caption))
            if illuminated and not below and not behind and self.cloud < 0.75 and body['up'] < 55:
                reflections.append(f'<g class="reflection" opacity="{(.3 * lit if moon else .5)*(1-self.cloud)}">')
                for i in range(14):
                    at = x + (scatter(i, 14) - 0.5) * (4 + i)
                    long = (3 + i * 0.9) * (0.6 + scatter(i, 13))
                    level = h + 2 + (self.water - h) * i / 14
                    reflections.append(line([(at - long, level), (at + long, level)], color, 1.4))
                reflections.append('</g>')
        self.out.extend(reflections)
        return marks

    def shore(self, y):
        for x in range(-2, int(self.w) + 5, 4):
            a = x / self.w * 2 * pi
            yield x, y + 2.4 * sin(a * 1.4 + 0.6) + 1.1 * sin(a * 3.7)

    def sea(self):
        w, h, k, add = self.w, self.horizon, self.k, self.out.append
        far = mix(self.shade('#1c2f57', '#3f86b4'), self.shade('#262b40', '#6d8494'), self.cloud * 0.35)
        self.near = mix(self.shade('#2b4a70', '#74c3c9'), self.shade('#33384d', '#8fa5a9'), self.cloud * 0.35)
        add(box(0, h, w, self.water + 6 - h, self.gradient('sea', far, self.near)))
        add(path(f'M0 {h}H{w}', stroke=PAPER, alpha=0.35))
        foam = 0.35 + 0.45 * self.light
        swell = clamp(self.swell, 0.3, 8) if 'height' in self.waves else 1
        for i in range(1, 16):
            part = (i / 16) ** 1.7
            y = h + (self.water - h) * part
            length, rise = (26 + 120 * part) * k, (0.5 + swell * 0.45) * part * k * 1.6
            x, j = -length * scatter(i, 8), 0
            while x < w:
                wide = length * (0.6 + 0.7 * scatter(i * 31 + j, 9))
                ridge = f'M{x:.1f} {y:.1f}c{wide*.35:.1f} {-rise:.1f} {wide*.65:.1f} {-rise:.1f} {wide:.1f} 0'
                white = self.speed >= 13 and (i+j)%4 == 0
                add(path(ridge, '#0f2742', alpha=.1+.14*part))
                add(path(ridge, stroke='#fff' if white else PAPER, width=1.8 if white else .6+part,
                         alpha=foam if white else .12+.16*part))
                x += wide + length*(.3+.8*scatter(i*17+j, 10))
                j += 1
        height = min(self.swell, 9)
        if not height:
            return
        face = self.gradient('breaker', '#8fdccf', '#10304f', 0.25 + 0.35 * self.light, 0.35)
        for i in range(min(1 + int(height), 4)):
            y = self.water - (9 + i * 10) * k
            thick = min(1.2 + height * 0.45, 4.5) * (1 - i * 0.18) * k
            if y - thick * 3 < h + 16:
                break
            shore = list(self.shore(y))
            for j in range(3):
                start = int(len(shore) * (j + scatter(i * 3 + j, 10) * 0.45) / 3)
                base = shore[start : start + int(len(shore) * (0.16 + 0.12 * scatter(i * 3 + j, 11)))]
                if len(base) < 3:
                    continue
                lip = [(x, y - thick * 1.3 * sin(n * pi / (len(base) - 1))) for n, (x, y) in enumerate(base)]
                add(path(points(lip + [(x, y + thick * 0.9) for x, y in reversed(base)]), face))
                add(f'<g opacity="{foam}">')
                add(line(lip, '#fff', round(thick, 2)))
                for n in range(int(10 + height * 5)):
                    x, y = lip[int(scatter(i * 41 + j * 7 + n, 25) * len(lip))]
                    r = (0.6 + scatter(n, 26) * 1.2) * (1 - i * 0.15)
                    add(dot(x, y + (scatter(n, 27) - 0.65) * thick * 3, round(r, 2), '#fff'))
                add('</g>')

    def sand(self):
        w, k, cut, water, add = self.w, self.k, self.cut, self.water, self.out.append
        dry = mix(self.shade('#5d5566', '#dcc49c'), self.shade('#4a4658', '#a89f94'), self.cloud * 0.2)
        lace = list(self.shore(water))
        add(path(points(lace) + f'V{cut+1}H-2Z', self.gradient('sand', dry, mix(dry, '#2c2a3c', 0.18))))
        if 'to' in self.tide:
            high = self.reach(self.tide['to'])
            if self.tide['rising']:
                add(path(points(self.shore(high)), stroke=PAPER, alpha=0.75, dash='3 4'))
            else:
                add(path(points(lace + list(self.shore(max(high, water)))[::-1]), self.shade('#3d3848', '#9c8264'), alpha=0.75))
        add(path(points(lace), stroke='#fff', width=2, alpha=0.5 + 0.4 * self.light))
        beach = cut - water
        add(box(0, water+3, w, min(beach*.3, 14*k), self.gradient('wash', self.near, self.near, .45, 0)))
        for i in range(int(110*k)):
            x, y = lace[int(scatter(i, 31)*len(lace))]
            r = .5+scatter(i, 32)*1.5
            add(oval('#fff', x+r, y+scatter(i, 34)*6*k-2+.65*r, 2*r, 1.3*r, (.2+.5*self.light)*scatter(i, 33)))
        for i in range(int(240*k)):
            y, r = water+8+scatter(i, 35)*(beach-8), .4+scatter(i, 36)*.8
            add(oval('#3b3040' if i%5 else '#fff4e0', scatter(i, 37)*w+r, y+.75*r, 2*r, 1.5*r,
                     .28 if i%5 else .15+.35*self.light))
        for part in (52, 74):
            y = water + beach * part / 100
            for i in range(7):
                x, length = w * (i + scatter(i, part)) / 7, (14 + 30 * scatter(i, 38)) * k
                add(path(f'M{x:.1f} {y:.1f}l{length/2:.1f} -1.5 {length/2:.1f} 1.5', stroke='#3b3040', alpha=0.22))
        weed = self.shade('#33303a', '#6d5a3e')
        for i in range(int(46 * k)):
            x = scatter(i, 39) * w
            y = water + beach * 0.4 + 2.5 * sin(x / 37) + scatter(i, 40) * 3
            add(path(f'M{x:.1f} {y:.1f}l{2+scatter(i, 41)*4:.1f} {(scatter(i, 42)-.5)*3:.1f}', stroke=weed, width=1.3, alpha=0.8))

        dune = self.gradient('dune', self.shade('#6a6070', '#ead7ae'), self.shade('#4c4557', '#c4a87e'))
        bend = min(self.speed / 30, 1) * self.across
        for start, span, height, blades in [(0, w * 0.27, 24 * k, 34), (w * 0.82, w * 0.18, 13 * k, 16)]:
            a, b, c, d = cut - height, cut - height * 1.15, cut - 2, cut + 1
            if start:
                a, b, c, d = d, c, b, a
            add(path(f'M{start} {cut+1}V{a}C{start+span*.45} {b} {start+span*.65} {c} {start+span} {d}V{cut+1}Z', dune))
            for i in range(blades):
                part = scatter(i, 44 if start else 43)
                x = start + span*(.35+part*.65 if start else part*.7)
                foot, tall = cut-height*(part if start else 1-part)*.7+2, (10+scatter(i, 11)*24)*k
                tx, ty = x+(scatter(i, 12)-.5)*12+bend*22*k, foot-tall*(1-abs(bend)*.35)
                add(path(f'M{x:.1f} {foot:.1f}C{x:.1f} {foot-tall/2:.1f} {(x+tx)/2:.1f} {ty:.1f} {tx:.1f} {ty:.1f}',
                         stroke=self.shade('#4f665e', '#5f7f47' if i%3 else '#8d9a55'), width=1.2))
                if i%6 == 0:
                    for n in range(5):
                        add(oval(self.shade('#8a7a5a', '#d9b36a'), tx + n * (1.2 + bend * 2), ty + n * 2.6 - 0.75, 3, 4.5))
        if self.toward is not None:
            self.windsock()

    def windsock(self):
        k, add, speed = self.k, self.out.append, self.speed
        right, away = self.across, cos(radians(self.toward))
        # Leave the projected ring and its downwind dot entirely above the cut.
        clearance = max(16, 4.5 - 15.12 * away if speed >= 1 else 0)
        x, y = self.w * 0.2, self.cut - (clearance + 62) * k
        self.held.append((x - 50 * k, y - 40 * k, 100 * k, 116 * k))
        add(f'<g class="windsock" transform="translate({x} {y}) scale({k})">')
        add('<ellipse cy="62" rx="30" ry="15.12" fill="#3a2a1c" fill-opacity=".22" '
            'stroke="#fff3dc" stroke-opacity=".75" stroke-width="1.2"/>')
        if speed >= 1:
            a, b = right * 30, 62 - away * 15.12
            add(path(points([(-away * 5, 62 - right * 2.52), (a, b), (away * 5, 62 + right * 2.52)]), INK, alpha=0.5))
            add(oval(INK, a, b, 9, 9, 0.8) + dot(a, b, 3, '#f5793a'))
        add(path('M0 62V0', stroke=INK, width=4, alpha=0.55) + path('M0 62V0', stroke=PAPER, width=2))
        streaks = []
        for off, up in [(-14, 4), (14, 4), (-24, -6), (24, -6)][: sum(speed >= n for n in (1, 8, 19, 32))]:
            d = points((away * off - right * t, 0.72 * (away * t + right * off) - up) for t in (38, 15))
            streaks.append(path(d, stroke=INK, width=4, alpha=0.45) + path(d, stroke='#f7f3ea', width=2, alpha=0.95))
        if away < 0:
            self.out.extend(streaks)

        # Project successive rings along the drooping cone, farthest bands first.
        droop = 1.5 if speed < 1 else (1 - min(speed / 15, 1)) * 0.45

        def ring(t, color, grow=0, rim=False):
            angles = [droop * (t * (i + 0.5) / 24) ** 2 for i in range(24)]
            far, down = sum(map(cos, angles)) * t / 24, sum(map(sin, angles)) * t / 24
            size = 1 - 0.3 * away * far
            cx, cy = 50 * far * right * size, 50 * (down - far * away * 0.72) * size
            angle, r = droop * t * t, (11 - 6.5 * t) * size + grow
            dx, dy = right * cos(angle), sin(angle) - away * 0.72 * cos(angle)
            flat = max(sqrt(max(1 - dx * dx - dy * dy, 0)), 0.22)
            pen = ' stroke="#f7f3ea" stroke-width="1.2"' if rim else ''
            return (f'<ellipse transform="translate({cx:.2f} {cy:.2f}) rotate({degrees(atan2(dy, dx)):.1f})" '
                    f'rx="{r*flat:.2f}" ry="{r:.2f}" fill="{color}"{pen}/>')

        add('<g opacity=".55">' + ''.join(ring(i / 40, INK, 1.4) for i in range(41)) + '</g>')
        for i in (range(5) if away < 0 else reversed(range(5))):
            for step in range(13):
                add(ring((i + step / 12) / 5, '#f7f3ea' if i % 2 else '#f5793a'))
        add(ring(1 if away < 0 else 0, '#5a2413', rim=True))
        if away >= 0:
            self.out.extend(streaks)
        if self.wind.get('bugs'):
            color = self.shade('#d9d4e8', '#2b2620')
            add('<g class="midges">')
            for a, b in [(30, 30), (41, 23), (45, 36)]:
                add(oval(color, a, b, 3.6, 2.4) + path(f'M{a-3.5} {b-3.5}l3.5 3.5 3.5 -3.5', stroke=color, width=0.9))
            add('</g>')
        add('</g>')

    def measure(self):
        """The tide, depth and swell share one vertical scale. Return the usable water and its bed."""
        w, h, cut, k, add = self.w, self.h, self.cut, self.k, self.out.append
        tide, waves = self.tide, self.waves
        add(box(0, cut, w, h - cut, self.gradient('section', '#223052', '#11162a')))
        span, depth, swell = self.span, self.depth, self.swell
        offshore = waves.get('length') and waves.get('far') and waves.get('offshore', 0) > 1.1
        # Fit the bed and the lowest trough below the crest labels. Below low water the
        # station needs up to 60 px plus 27 for the panel, the dial 42 plus 41 for the thermometer.
        ceiling = cut + 50
        unit = min((h - 9 - ceiling) / (span + depth + .68 * swell),
                   (h - 88 - ceiling) / (span + swell))
        fall, tall = depth * unit, swell * unit
        top = ceiling + .68 * tall
        foot = top + span * unit
        floor = foot + fall
        ground = [(0, top-15), (.35*w, top-12), (.42*w, top), (.56*w, foot), (.63*w, foot+.5*fall),
                  (.71*w, foot+.22*fall), (.86*w, floor), (w, floor+2)]

        def bed(x):
            for i, ((a, b), (c, d)) in enumerate(zip(ground, ground[1:])):
                if x <= c:
                    t = (x - a) / (c - a)
                    return b + (d - b) * (ease(t) if i >= 3 else t)
            return floor + 2

        def level(feet):
            return clamp(foot - (feet - tide['low']) * unit, top, foot)

        def reach(y):
            return w * (0.42 + 0.14 * (y - top) / (foot - top))

        sea = level(tide['height']) if 'height' in tide else (top + foot) / 2
        edge, middle = reach(sea), 0.76 * w
        period = waves.get('period', 0)
        length = clamp((period if period > 0 else 7) * 12, 80, 112) * k

        def wave_height(x):
            return min(tall, max(bed(x) - sea, 0) * .78)

        def surface(x, behind=False):
            size = wave_height(x)
            if behind:
                x += length * 0.45
            turn = (x - middle - length / 2) / length * 2 * pi
            near = 1 - clamp((x - edge) / (0.4 * w))
            crest = ((1 + cos(turn + near * 0.5 * sin(turn))) / 2) ** (1.6 + near * 1.6)
            return sea - size * (crest - 0.32) * (0.6 if behind else 1) - (3 if behind else 0)

        def under(run, color, stroke=None, width=1, alpha=1, fill=1):
            d = points(run)
            add(path(d + f'V{h}H{run[0][0]:.1f}Z', color, alpha=fill))
            if stroke:
                add(path(d, stroke=stroke, width=width, alpha=alpha))

        xs = [edge - 4 + 2 * i for i in range(int((w - edge + 6) / 2) + 1)]
        under([(x, surface(x, True)) for x in xs], '#2a6f95', fill=0.28)
        under([(x, surface(x)) for x in xs], self.gradient('deep', '#2a6f95', '#122d52', 0.8, 0.7), '#bfeaf5', 1.6, 0.9)
        ray = self.gradient('ray', '#bfeaf5', '#bfeaf5', 0.09, 0)
        for i in range(5):
            x = edge + (w - edge) * (0.12 + 0.2 * i)
            add(path(f'M{x} {sea+6}h9L{x-6} {floor}h-20Z', ray))
        if tall > 1:
            for x in (0.69 * w, 0.88 * w):
                for i in range(4):
                    y, r = sea + 9 + (floor - sea - 16) * i / 4, max(wave_height(x) * 0.5, 5) * 0.62**i
                    high = r * (1 - i * 0.2)
                    if y + high > bed(x):
                        break
                    add(f'<ellipse cx="{x}" cy="{y}" rx="{r}" ry="{high}" fill="none" stroke="#bfeaf5" '
                        'stroke-width=".8" opacity=".3"/>')
            for i in range(26):
                x, r = edge + 4 + i * 2.6, 0.7 + i % 4 * 0.35
                add(oval('#fff', x + r, surface(x) - 1 - i * 7 % 5 + r, 2 * r, 2 * r, 0.7 - i * 0.02))
        under([(x, bed(x)) for x in range(0, int(w) + 3, 3)], '#2b2733', '#d9bd94', 1.2, 0.7)
        for i in range(130):
            x = w * (i * 61 % 131) / 131
            deep = h - bed(x) - 4
            if deep >= 4:
                add(oval('#d9bd94', x + 0.8, bed(x) + 3.8 + deep * (i * 29 % 97) / 97, 1.6, 1.6, 0.18))
        for x in (.93*w, .975*w):
            add(line([(x, sea-12), (x, bed(x))], '#7d6752', 4))
        add(line([(.915*w, sea-12), (w, sea-12)], '#7d6752', 3))

        def dimension(x, y, a, b):
            tick = 'm0 -4v8' if y == b else 'm-4 0h8'
            add(path(f'M{x} {y}L{a} {b}M{x} {y}{tick}M{a} {b}{tick}', stroke=PAPER, alpha=0.85))

        # Reserve the model captions before placing the current tide reading.
        x = 8
        for title, key in (('model seas', 'text'), ('assumed depth', 'depth')):
            if waves.get(key):
                self.note(x, cut + 4, title, size=10, color=TINT)
                x += (len(title) + 1) * 6.2
                self.note(x, cut + 4, waves[key], size=10)
                x += len(waves[key]) * 6.2 + 14
        if 'to' in tide:
            up, down = level(tide['to']), level(tide['from'])
            goal, tip = (up, 7) if tide['rising'] else (down, -7)
            center = (up + down) / 2
            high, low = min(up, center - 17), max(down, center + 17)
            for y in (up, down):
                start = 78 + len(tide['until']) * 8 if y == goal else 63
                if start < reach(y):
                    add(path(f'M{start} {y}H{reach(y)}', stroke=PAPER, alpha=0.5, dash='2 3'))
            dimension(58, up, 58, down)
            if abs(goal - sea) > 7:
                add(line([(58, sea), (58, goal + tip)], TINT, 3))
            add(path(f'M58 {goal}l-5 {tip}h10Z', TINT))
            self.note(50, high - 7, tide['top'], align=1)
            self.note(50, low - 7, tide['bottom'], align=1)
            self.note(70, (high if tide['rising'] else low) - 9, tide['until'], size=12 if w < 460 else 13, bold=True)
            self.note(70, center - 7, tide['togo'])
            for level_y in (sea - 18, high - 28):
                if free((edge - 2, level_y, 50, 15), self.held):
                    self.note(edge + 1, level_y, tide['level'], bold=True)
                    break
            else:  # A small range leaves room beside the distance to go.
                self.note(reach(foot) + 1, center - 7, tide['level'], bold=True)
            self.note(8, low + 13, tide_caption(tide), size=10)
            self.note(8, low + 28, tide.get('station'), room=w * 0.5)
        elif tide:  # older boards with just the readings
            self.note(8, top, tide_caption(tide), size=10)
            for i, key in enumerate(('level', 'until', 'togo', 'station'), 1):
                self.note(8, top + 16 * i, tide.get(key), room=w * 0.45)
        if waves:
            first, second = middle - length / 2, middle + length / 2
            crest, trough = surface(second), surface(middle)
            over = crest - 7
            if waves.get('length'):
                dimension(first, over, second, over)
                self.note(middle, over - 17, waves['length'], align=0.5)
                if offshore:
                    y = over - 26
                    end = first + length * waves['offshore']
                    shown = min(end, w - 4)
                    add(path(f'M{first} {y}H{shown}', stroke=TINT, alpha=0.8, dash='4 3' if end > shown else ''))
                    tick = 'm-6 -4l6 4-6 4' if end > shown else 'm0 -4v8'
                    add(path(f'M{first} {y-4}v8M{shown} {y}{tick}', stroke=TINT))
                    self.note(middle, y - 15, waves['far'] + ' offshore')
                    self.held.append((first - 6, y - 18, shown - first + 12, 24))
            self.held.append((middle - 30, over - 18, 60, trough - over + 36))
            add(path(f'M{second} {crest}H{middle}', stroke=PAPER, alpha=0.5, dash='2 3'))
            dimension(middle, crest, middle, trough)
            if waves.get('every') and period > 0:
                self.held.append((middle - 22, trough + 18, 26, 30))
                add(f'<g transform="translate({middle-9} {trough+33})">')
                add(f'<circle r="9" fill="{INK}" fill-opacity=".45" stroke="{PAPER}" stroke-width="1.5"/>')
                angle = clamp(period / 20, 0.02, 0.99999) * 2 * pi
                add(path(f'M0 0V-6.5A6.5 6.5 0 {int(angle>pi)} 1 {6.5*sin(angle)} {-6.5*cos(angle)}Z', TINT))
                add(path('M0-9V-12', stroke=PAPER, width=2) + '</g>')
                self.note(middle + 5, trough + 24, waves['every'], bold=True, size=14)
            if waves.get('depth'):
                x = edge
                while x < w - 4 and bed(x) < sea + fall:
                    x += 1
                ticks = (x - 5, sea, 10, fall)
                if self.assumed_depth == depth and free(ticks, self.held):
                    dimension(x, sea, x, sea + fall)
                    self.held.append(ticks)
        self.temperature()
        return (edge + 8, sea + 14, w - edge - 14, floor - sea - 14), bed

    def temperature(self):
        year = self.scene.get('water')
        water, add = self.scene.get('water_c'), self.out.append
        if year:
            w, y = min(self.w * 0.56, 278), self.h - 27
            self.held.append((8, y, w, 21))
            add('<g opacity=".8">' + box(8, y, w, 21, INK, 6) + '</g>')
            for dy in (7, 11, 15):
                add(path(f'M13 {y+dy}q2 -2 4 0t4 0 4 0', stroke=TINT, width=1.4))
            self.note(w + 16, y + 5, water_caption(year['now']), size=10)
            left, right = 66, w - 86
            part = clamp((year['now'] - year['low']) / (year['high'] - year['low'])) if year['high'] > year['low'] else 0.5
            add(box(left, y + 9, right - left, 3, TRACK, 1.5))
            add(dot(left + (right - left) * part, y + 10.5, 4.5, COLORS['good'] if part >= 0.8 else TINT))
            self.note(left - 8, y + 4, year['least'], align=1, color=DIM)
            self.note(right + 8, y + 4, year['most'], color=DIM)
            self.note(w - 9, y + 2, year['text'], align=1, size=13, bold=True, color=PLAIN)
            self.note(w - 6, y + 4, '↑' if year['trend'] > 0 else '↓' if year['trend'] < 0 else '−', color=DIM)
        elif water is not None:
            x, y = self.w - 70, self.h - 17
            heat = ['#89b4fa', '#74c7ec', '#94e2d5', '#a6e3a1', '#f9e2af', '#fab387', '#f38ba8']
            at = clamp((water + 7) / 45) * 6
            i = min(int(at), 5)
            color = mix(heat[i], heat[i + 1], at - i)
            add(box(x - 3, y - 21, 6, 21, PAPER, 3) + dot(x, y, 5, PAPER))
            add(dot(x, y, 3.5, color) + line([(x, y), (x, y - 18 * clamp(water / 32, 0.05))], color, 3))
            self.note(x - 12, y - 10, water_caption(water), align=1, size=10)
            self.note(x + 9, y - 11, f'{water:.0f}°C top')
            self.held.append((x - 8, y - 24, 78, 31))

    def inhabit(self, rooms, bed):
        """Keep the collector's order, including the index of a sighting left to the list."""
        for n, one in enumerate(self.scene.get('life', ())):
            if not one:
                continue
            name = one['icon']
            home = HABITATS.get(name)
            if not home or (name in DAY_ACTIVE and (self.dark == 1 or self.kind == 'storm')):
                continue
            if name in BUTTERFLIES and self.kind in ('rain', 'snow'):
                continue
            left, top, across, deep = rooms[home]
            if home == 'finds' or name in SMALL:
                base = 13
            elif name in SMALL_FISH:
                base = 20
            else:
                base = 24 if home in ('edge', 'sand') and name != 'horseshoe' else 33
            w = base * self.k * (0.82 + 0.36 * clamp(one['chance'] / 40))
            h = w * 28 / 36
            if across <= w or deep <= h * 0.7:
                continue
            span, rise = across - w, max(deep - h, 0)
            spots = [(left + (n * 0.618 + i * 0.3819) % 1 * span, top + (n * 0.417 + i * 0.7549) % 1 * rise) for i in range(240)]
            along, down = LIES.get(name, (None, None))
            if along is not None:
                a = clamp(self.w * along - w / 2, left, left + span)
                b = top + down * max(bed(a + w / 2) - h - 3 - top, 0)
                spots += [(a, b)] + [(left + i / 59 * span, b) for i in range(60)]
                spots.sort(key=lambda p: hypot(p[0] - a, 2 * (p[1] - b)))
            for x, y in spots:
                if down == 1:  # bottom fish have no open-water fallback
                    y = bed(x + w / 2) - h - 3
                    if y < top:
                        continue
                rect = (x, y, w, h)
                if not free(rect, self.held, w * 0.06, h * 0.08):
                    continue
                if home == 'water' and y + h > min(bed(x), bed(x + w)) - 2:
                    continue
                self.held.append(rect)
                self.out.append(
                    f'<g data-icon="{name}" data-habitat="{home}" transform="translate({x:.2f} {y:.2f}) scale({w/36:.5f})">'
                )
                if home == 'finds':
                    self.out.append(oval('#1e1410', 18, 22.68, 30.24, 8.4, 0.35))
                    self.out.append(f'<g transform="rotate({n*47%50-25} 18 14)">')
                self.out.append(animal(name, self.scene.get('month', 0)))
                self.out.append('</g></g>' if home == 'finds' else '</g>')
                break


BUTTERFLIES = {'monarch', 'butterfly'}
DAY_ACTIVE = BUTTERFLIES | {'osprey', 'royaltern', 'gannet', 'pelican'}
SMALL = BUTTERFLIES | {'coquina', 'crab', 'ghostcrab', 'molecrab', 'manowar', 'jelly', 'jellyfish', 'combjelly'}
SMALL_FISH = {'fish', 'spot', 'croaker', 'puffer', 'pompano', 'whiting', 'mullet', 'leaper'}

# Fish prefer their usual distance offshore and depth, from surface (0) to bottom (1).
LIES = dict(pompano=(.55, .9), whiting=(.59, 1), stingray=(.57, 1), ray=(.6, 1), reddrum=(.63, 1),
            spot=(.64, .85), croaker=(.66, 1), flounder=(.91, 1), blackdrum=(.93, 1), puffer=(.95, 1),
            speckledtrout=(.9, .5), sheepshead=(.93, .55), bluefish=(.82, .15), spanish=(.86, .15),
            kingmackerel=(.95, .15), weakfish=(.8, .9), smallshark=(.8, .85), dogfish=(.77, .95),
            jelly=(.76, .1), combjelly=(.68, .15))
HABITATS = {key: home for home, names in {
    'sky': 'bird osprey royaltern butterfly monarch',
    'sea': 'gannet skimmer loon scoter pelican whale rightwhale humpback dolphin shark turtle seaturtle mullet leaper',
    'edge': 'sanderling willet oystercatcher turnstone molecrab coquina',
    'sand': 'seal laughinggull ringbill cormorant crab ghostcrab horseshoe turtletracks manowar',
    'finds': 'shell shellbed eggcase sharktooth whelk sanddollar seastar',
    'water': 'fish jellyfish',
}.items() for key in names.split()} | dict.fromkeys(LIES, 'water')


def animal(name, month=0):
    """Scene poses and field marks in the Mac's 36 × 28 coordinates."""
    ink, black, white, gold = '#101523', '#292d3d', '#f7f5ea', '#ffcf66'
    slate, ice, sand, grey = '#63778b', '#cce7ed', '#eac38b', '#9cabb6'
    foam, back, shade = '#eaf6ff', '#8c96a8', '#565e72'
    out = []

    def paint(color, d, pen=0, alpha=1):
        out.append(path(d, 'none' if pen else color, color if pen else None, pen, alpha))

    def spot(color, x, y, w, h, alpha=1):
        out.append(oval(color, x, y, w, h, alpha))

    def eye(x, y, rim=white):
        spot(rim, x, y, 3.4, 3.4)
        spot(ink, x, y, 2, 2)

    def group(transform):
        out.append(f'<g transform="{transform}">')

    def end():
        out.append('</g>')

    def fish(back, depth, fin, fork, belly=ice):
        top, bottom = 14 - depth, 14 + depth
        paint(fin, f'M26 13L35 6 {fork} 14 35 22 26 15')
        paint(fin, f'M10 {bottom-2}L13 {bottom+2} 14 {bottom-2} 19 {bottom-3} 23 {bottom} 24 16')
        paint(back, f'M1 14C{3 if depth >= 9 else 8} {top-4} 17 {top} 28 12.5C29 16 15 {bottom+5} 1 14')
        paint(belly, f'M1 14C10 16 21 14 28 14C17 {bottom+2} 8 {bottom+2} 1 14')
        paint(fin, 'M9 14L16 16 11 18')
        paint(slate, 'M7 11C9 13 9 16 7 17', 0.8)
        eye(5, 12, gold)

    def wake():
        paint('#84c5db', 'M3 21C11 19 23 23 33 20', 1.5)
        paint('#5382a6', 'M12 24H24', 1)

    if name == 'pelican':
        for x, y in [(6.5, 20), (19, 14), (31.5, 8)]:
            group(f'translate({x} {y}) scale(.62)')
            paint('#7a6a60', 'M-4 0C-4-5-2-9 2-12C1-8 1-4 2 0')
            paint('#a8978a', 'M-6-1C-2-2 4-2 8 0H11L9 2C4 4-3 4-6 1M-8-3L-4-1.5-6 1')
            paint('#8f7d70', 'M-2-.5C-2.5-5-.5-8.5 1.5-9.5C5-10 9-12 13-14C9-9 6-4 5 .5')
            paint('#3d3330', 'M6-11L13-14 9.5-9.5')
            spot('#f3ead2', -7.42, -3.06, 4.52, 4.19)
            paint('#d9a65c', 'M-8.5-4.6L-15 1.6-14.4 2.4C-11 .5-8 0-6.5-1.6')
            spot(ink, -8.06, -3.71, 1.13, 1.13)
            end()
    elif name == 'scoter':
        for x, y, u in [(6.5, 18, -1), (19, 14, 1), (31.5, 11, -1)]:
            group(f'translate({x} {y}) scale(.72)')
            paint('#0f1018', 'M-6-1.2C-3-1-2-2.6 2-2.4L8-.5C6 0 4 2.6 0 2.4C-3 2.2-4 1-6 1')
            paint('#0f1018', f'M-2-1C-1 {3*u-2} 1 {6*u-1} 4 {8*u}C4 {4*u} 3.5 {2*u} 3 0')
            spot('#0f1018', -6.39, -0.28, 4.44, 3.75)
            paint('#f09a4a', 'M-8-1L-11 .6-8 1.2')
            spot(white, -5, -0.97, 1.53, 1.25)
            end()
    elif name == 'gannet':
        group('rotate(22 18 14)')
        for side in (-1, 1):
            group(f'translate(18 0) scale({side} 1)')
            paint(white, 'M1.5 13C9 6 9 4 8 0C5 5 2 7 1 8')
            paint('#20232f', 'M8 0L9 5.5 6 4.5')
            end()
        paint(white, 'M18 20C14.5 16 15.5 9 18 2C20.5 9 21.5 16 18 20')
        spot('#f2d58a', 18, 16.5, 3.4, 4)
        paint('#9fb0c0', 'M16.9 18L18 23 19.1 18')
        spot(ink, 17.2, 17, 0.8, 0.8)
        end()
        for x, y in [(9, 26), (14, 25), (10.5, 23)]:
            spot(foam, x, y, 1.2, 1.6, 0.85)
        spot(foam, 13, 27, 11, 1.4, 0.85)
    elif name == 'dolphin':
        for x, y, s in [(6, 17, 0.7), (19, 20, 1), (31, 16, 0.65)]:
            group(f'translate({x} {y}) scale({s})')
            paint(back, 'M-9 3C-5-3 4-3 9 3M-3-1C-1-6 1-7 4.5-7C3.5-5.5 3.5-3.5 4.5-1')
            end()
            spot(foam, x, y + 3 * s, 20 * s, 1.6, 0.85)
    elif name == 'humpback':
        paint(shade, 'M16 23C17 17 17 14 17 12C14 9 8 9 3 3C10 5 15 5 18 9C21 5 26 5 33 3C28 9 22 9 19 12C19 16 19 19 21 23')
        spot(foam, 18, 23.5, 16, 2.6, 0.85)
        for x, y in [(10, 20), (26, 21), (7, 23), (29, 23)]:
            spot(foam, x, y, 1.6, 2.2, 0.85)
    elif name in ('whale', 'rightwhale'):
        paint(shade, 'M6 23C11 16 25 15 33 23')
        if name == 'whale':
            paint(shade, 'M23 19L28 16.5 28.5 21')
        for side in ((0,) if name == 'whale' else (-1, 1)):
            for i in range(5):
                spot(foam, 13 + side * (1.5 + 1.6 * i), 15 - 2.6 * i, 2.2 + 0.7 * i, 2.6 + 0.4 * i, 0.75 - 0.1 * i)
        spot(foam, 19, 23.5, 32, 2, 0.85)
    elif name == 'seal':
        spot('#1e1410', 18, 24, 32, 5, 0.35)
        paint('#9a9089', 'M4 15C8 13 11 16 13 18C18 21 24 18 29 17L31 13 33 16 36 15 33 19C29 24 22 25 14 24C8 23 3 20 4 15')
        spot('#9a9089', 7, 16, 8, 7)
        spot('#2a2430', 6, 14.8, 1.4, 1)
        spot('#2a2430', 3.6, 16.6, 2, 1.6)
        for x, y in [(15, 21), (20, 22), (24, 20)]:
            spot('#756b68', x, y, 2.4, 1.6)
    elif name == 'royaltern':
        for side in (-1, 1):
            group(f'translate(18 0) scale({side} 1)')
            paint('#d5dee4' if side < 0 else '#f0f3f5', 'M0 11C3 3 9 0 17 1C10 4 7 9 1 15')
            paint('#59616e', 'M17 1L12 1.4 10 3.6')
            end()
        paint(white, 'M18 9C22 11 22 16 20 19L23 26 19.5 22 18 27 17 21C14 17 14 12 18 9')
        spot(white, 15.6, 14.6, 5.4, 5)
        paint(ink, 'M14 12.4C16 11 19 12 19.6 14C17 13.4 15 13.4 14 12.4')
        paint('#ff8520', 'M13.2 15L15.4 16.8 9.5 22.5')
        spot(ink, 15, 14.3, 0.9, 0.9)
    elif name in ('turtle', 'seaturtle'):
        paint('#8a5a3c', 'M14 22C17 14 29 14 33 22')
        paint('#b57b4f', 'M18 22C21 17 27 17 29 22')
        paint('#c99362', 'M7 22C6 17 7 14 10 14C13.5 14 13 18 12.5 22')
        spot(ink, 9, 16.2, 1.2, 1.2)
        spot(foam, 20, 23, 30, 2, 0.85)
        spot(foam, 10, 25, 9, 1.2, 0.85)
    elif name == 'molecrab':
        for x, y in [(7, 21), (19, 16), (28, 23)]:
            group(f'translate({x} {y})')
            paint(foam, 'M-5.5 4.9L0 1.6 5.5 4.9 4.9 5.3 0 2.5-4.9 5.3', alpha=0.8)
            paint(foam, 'M-4 6.4L0 4 4 6.4 3.4 6.8 0 4.9-3.4 6.8', alpha=0.45)
            spot('#d9c8af', 0, -0.5, 3.4, 4)
            for a in (-0.8, 0.8):
                spot(ink, a, -1.6, 0.8, 0.8)
            end()
    elif name == 'coquina':
        colors = ['#ffc372', '#d6a0da', '#f2e3c6', '#f0907e', '#9fb8e0', '#f3d36a']
        for color, (x, y, angle) in zip(
            colors, [(6, 18, 20), (13, 23, -35), (18, 16, 55), (23, 21, 10), (29, 17, -20), (31, 24, 40)]
        ):
            group(f'translate({x} {y}) rotate({angle})')
            paint(color, 'M-4.5 .5C-1-3 3-2.5 3.5 0C2 2-2 1.8-4.5 .5')
            paint(white, 'M-3.5 .4L2.6-1.2 2.8-.4', alpha=0.6)
            end()
    elif name == 'loon':
        paint('#796e68', 'M6 21L8 9C11 4 14 13 17 13C23 11 28 16 34 14C30 21 22 22 6 21')
        spot('#978b80', 10, 10, 10, 10)
        paint(white, 'M5 11 9 12 12 17 15 19 28 20 28 21 6 21')
        paint(ice, 'M0 11 7 9 7 12')
        paint('#554f50', 'M13 16C19 10 26 15 32 15C24 18 19 19 13 16')
        eye(9, 9)
        wake()
    elif name == 'osprey':
        for side in [-1, 1]:
            group(f'translate(18 0) scale({side} 1)')
            paint(white, 'M1 11C5 7 8 4 10 4C13 6 15 10 18 11L18 17C15 15 12 11 9 11C6 12 3 15 0 18')
            paint('#6e5b50', 'M1 11L0 18L4 15L6 9')
            paint('#6e5b50', 'M6 7.5L10 3.5L12 6.5L9 8.5')
            paint('#9b8879', 'M4 13.5 8 10 11 11 17 16', 1.3)
            end()
        paint('#9b8879', 'M16 17L14 26L22 26L20 17')
        for y in [21.5, 24.5]:
            paint('#514541', f'M15.5 {y} 20.5 {y}', 1)
        spot(white, 18, 14, 5.4, 12)
        spot(white, 18, 7.5, 5.6, 5.6)
        paint('#3a302d', 'M15 7.5 21 7.5', 1.6)
        paint(gold, 'M17 5L18 2.5L19 5')
        paint('#8fb4c8', 'M18 15C21.5 18 21.5 23 18 26C14.5 23 14.5 18 18 15')
        paint('#8fb4c8', 'M18 25L21.5 29L14.5 29')
        paint('#1b1d28', 'M17.2 17.5 17.3 17.6', 1.5)
        for x in [15, 21]:
            paint('#6e5b50', f'M{x} 19 {x+(18-x)*0.5} 20', 1.4)
    elif name in ('laughinggull', 'ringbill'):
        laughing = name == "laughinggull"
        hood = laughing and 4 <= month <= 9
        bill = gold if not laughing else '#ee4340' if hood else '#4a3a40'
        for x in [17, 22]:
            paint('#6a4a4a' if laughing else gold, f'M{x} 18 {x} 26 {x-4} 26', 1.5)
        paint(white, 'M8 10C7 1 18 0 19 9C20 12 28 13 35 15C25 23 8 24 8 10')
        paint(slate if laughing else grey, 'M14 14C18 8 25 13 34 12C30 17 18 20 14 14')
        paint(black, 'M24 13 35 11 32 14 35 15 26 17')
        if hood:
            paint(black, 'M7 9C7 0 19 0 19 9C16 13 9 15 7 9')
            paint(white, 'M10 5 13 4.5', 1)
        else:
            spot(white, 13, 8, 11, 11)
            if laughing:
                spot(grey, 15.5, 6.5, 5, 4)
        paint(bill, 'M9 6.5C5 7 1.5 7.5 1 10C1.2 11.2 2.4 11 2.6 10C5 9.8 7 10.3 9 10.8')
        if not laughing:
            paint(black, 'M3.6 7.6 5.2 7.2 5.4 9.9 3.8 10')
        eye(11, 7.5, white if hood else gold)
    elif name == 'cormorant':
        paint(grey, 'M1 5 10 9 18 12 26 9 35 5', 1.6)
        paint(slate, 'M15 13 15 5C14 0 21 1 21 6L21 13', 2)
        paint(black, 'M0 5 10 9 18 12 26 9 36 5 34 13 32 11 31 16 29 14 27 18 21 16 22 26 14 26 15 16 9 18 7 14 5 16 4 11 2 13')
        for side in [-1, 1]:
            paint(slate, f'M18 13 {18+side*9} 11 {18+side*14} 8', 1.6)
            x = 18 + side * 3
            paint(sand, f'M{x} 21 {x+side} 24 {x+side*4} 24', 1.2)
        spot('#394457', 18, 15, 9, 13)
        paint(black, 'M15 16 15 5 20 4 21 16')
        spot(black, 17, 5, 8, 7)
        paint(sand, 'M7 6 8 4 14 4 14 6 9 6 8 8')
        paint('#ff892b', 'M12 6 17 5 16 10 14 9')
        eye(16, 4, '#78dbcf')
    elif name == 'turnstone':
        paint('#ff892b', 'M16 18 13 25 9 25', 2)
        paint('#ff892b', 'M20 18 23 25 19 25', 2)
        paint(white, 'M5 11C5 4 13 3 16 10C20 11 24 10 34 13C27 22 11 25 5 11')
        paint(black, 'M5 10 9 9 12 12 16 9 20 12 14 20 8 17')
        paint(black, 'M6 8C7 4 14 4 16 10C11 7 10 8 6 8')
        paint(black, 'M16 14C21 8 26 11 34 13C28 16 22 19 16 14')
        paint('#c46836', 'M16 13 21 10 27 12 23 16')
        paint(white, 'M25 12 28 12 26 16 23 16')
        paint(slate, 'M0 12 6 9 7 12')
        paint(ink, 'M0 12 6 10 7 12')
        eye(9, 9)
    elif name == 'oystercatcher':
        for x in [21, 25]:
            paint('#f5a7a8', f'M{x} 17 {x-1} 26 {x-4} 26', 1.6)
        paint(white, 'M14 13 33 13C29 23 16 23 14 13')
        paint(slate, 'M11 9C11 2 21 1 22 9', 1.6)
        paint(black, 'M11 9C11 2 21 1 22 9C25 11 30 10 36 14C27 15 20 10 18 19C12 17 11 12 11 9')
        paint('#544d4d', 'M19 13C23 8 28 10 35 14C27 14 24 18 19 13')
        paint('#ff5024', 'M0 11 12 7 14 10 0 13')
        eye(15, 8, '#ff6729')
        spot(gold, 15, 8, 1.6, 1.6)
    elif name == 'skimmer':
        paint(white, 'M10 15C11 7 17 9 20 11C25 13 30 10 36 12C28 16 18 19 10 15')
        paint(black, 'M10 13C11 6 16 9 20 10C26 10 31 12 36 10C27 15 20 10 10 13')
        paint(slate, 'M17 11 22 2 35 0 26 5 23 12')
        paint(black, 'M18 14 24 13 34 20 24 18')
        paint('#ff5426', 'M12 11 14 14 7 20 5 16')
        paint(slate, 'M2 17 6 15 9 17 1 24 5 18')
        paint(ink, 'M2 17 6 15 9 17 2 23 6 17')
        eye(14, 11)
        paint('#84c5db', 'M1 23C9 25 20 21 34 23', 1.5)
        paint(ice, 'M2 23 7 21', 1)
    elif name in ('sanderling', 'willet'):
        raised = name == 'willet'
        x = 14 if raised else 10
        if raised:
            paint(grey, 'M18 17 15 26 12 26', 1.3)
            paint(grey, 'M21 17 24 26 21 26', 1.3)
        else:
            for leg in ('M16 17L11 25 7 25', 'M19 17L24 22 31 20'):
                paint(grey, leg, 1.9)
                paint(ink, leg, 1.1)
        paint('#bab6ae' if raised else white, f'M{x-5} 11C{x-6} 4 {x+4} 4 {x+5} 10C{x+9} 12 23 11 33 11C26 20 13 25 {x-5} 11')
        paint(grey, f'M{x-5} 10C{x-5} 4 {x+3} 4 {x+5} 10')
        paint('#72788c', f'M0 11 {x-4} 8 {x-4} 11')
        paint(ink, f'M0 11 {x-4} 9 {x-4} 11')
        eye(x - 1, 9)
        if raised:
            paint('#aaa397', 'M15 15 21 3 34 1 33 10 24 17')
            paint(black, 'M19 13 26 2 34 1 33 11 25 17')
            paint(white, 'M21 14 28 2 31 2 25 16')
        else:
            paint('#b3b5b7', 'M13 13C18 9 23 13 33 11C23 19 17 18 13 13')
            paint(black, 'M24 13 33 11 25 16')
            paint('#646976', 'M12 11 16 12 15 14 12 14')
    elif name == 'shellbed':
        paint('#f19c78', 'M7 24 8 20C0 15 -2 8 5 7C6 3 10 3 12 5C15 2 18 4 19 6C25 7 23 14 16 20L17 24')
        for x in [3, 7, 12, 17, 21]:
            paint('#ffdfad', f'M12 22 {x} {6 if x == 12 else 9}', 1.5)
        paint('#b09d91', 'M19 11C23 5 25 10 28 8C35 5 35 10 35 13C32 11 28 25 22 13')
        paint('#494655', 'M20 12 34 11 28 26')
        paint('#88716a', 'M20 12 24 12 28 26')
        paint('#c2a18d', 'M20 12 28 26 34 11', 0.7)
    elif name == 'sharktooth':
        paint('#483f44', 'M6 8 17 4 30 9C23 13 22 21 18 27C15 22 13 13 6 8')
        paint(ink, 'M10 9 26 9 18 27')
        paint(grey, 'M9 10 18 26 26 10', 1.2)
        paint(ice, 'M12 11 16 12 18 22')
        paint(sand, 'M4 12C3 1 8 0 17 5C26 0 32 2 32 12C26 12 21 8 17 9C11 9 9 13 4 12')
        paint('#b68866', 'M6 10C11 7 17 9 17 5C18 8 25 6 30 10', 1.3)
    elif name == 'whelk':
        paint(sand, 'M4 11 2 7 7 7 7 3 11 5 15 0 18 5 24 3 23 8 28 10 25 13C24 19 29 23 35 26C19 24 13 21 6 18')
        paint('#b87247', 'M6 16C12 18 14 6 23 10C14 4 11 15 6 12')
        paint('#ffe1b0', 'M5 10C10 12 13 3 22 7C13 0 11 10 5 10')
        paint('#914c39', 'M10 18C17 13 22 7 24 15C23 21 29 23 35 26C20 21 18 16 10 18')
        paint('#ffad72', 'M12 18C21 13 21 11 22 16C22 19 18 15 12 18')
    elif name == 'sanddollar':
        spot('#c5a886', 18, 14, 27, 27)
        spot('#ffedca', 18, 13, 26, 25)
        for i in range(5):
            group(f'translate(18 13) rotate({i*72})')
            paint('#a67159', 'M0 0C-5 -5 -2 -9 0 -10C2 -9 5 -5 0 0')
            paint('#5d4334', 'M-0.8 -5C-0.8 -10.5 0.8 -10.5 0.8 -5')
            end()
        spot(white, 18, 13, 3, 3)
    elif name == 'seastar':
        paint('#f08048', 'M1 10 13 9 18 0 22 9 35 10 25 17 29 27 18 21 7 27 11 16')
        for x, y in [(18, 5), (18, 9), (18, 13), (7, 12), (12, 13), (24, 13), (29, 12), (14, 17), (11, 22), (22, 17), (25, 22)]:
            spot('#ffd49c', x, y, 2.4, 2.4)
        spot('#c25036', 18, 17, 3, 3)
    elif name == 'eggcase':
        for x in [4, 15]:
            d = -2 if x == 4 else 2
            paint(grey, f'M{x} 9C{x+d*2} 1 {x-d} 0 {x-d} 4', 1.5)
            paint(grey, f'M{x} 19C{x+d*2} 27 {x-d} 28 {x-d} 24', 1.5)
        paint(black, 'M3 7C9 10 11 10 16 7C14 14 14 14 16 21C10 19 9 19 3 21C5 14 5 14 3 7')
        paint(grey, 'M3 7C9 10 11 10 16 7C14 14 14 14 16 21C10 19 9 19 3 21C5 14 5 14 3 7', 1)
        paint('#545465', 'M7 11 7 17', 1.4)
        for i in range(9):
            x, y = [26, 23, 24, 28, 31, 30, 26, 23, 24][i], i * 2.5 + 4
            spot('#ab7447', x, y + 1, 9, 4)
            spot(sand, x, y, 9, 3)
    elif name == 'turtletracks':
        for i, y in enumerate([1, 6, 11, 16, 21]):
            x, side = (25, 1) if i%2 else (11, -1)
            paint(sand, f'M{x-side*3} {y+1}C{x+side*4} {y-1} {x+side*9} {y+1} {x+side*8} {y+6}C{x+side*4} {y+3} {x} {y+4} {x-side*3} {y+4}')
            paint('#a47b55', f'M{x-side*5} {y+3} {x-side*4} {y+6}', 1.2)
    elif name == 'jelly':
        for x in range(6, 31, 3):
            paint('#b8adf3', f'M{x} 16C{x-3} 20 {x+2} 21 {x-1} 24', 1.2)
        paint('#8986d5', 'M3 17C3 -2 33 -2 33 17C27 22 9 22 3 17')
        paint(ice, 'M3 17C10 19 26 19 33 17', 1.4)
        for x in [14, 22]:
            for y in [8, 14]:
                spot('#ffdef1', x, y, 6.6, 5.8)
                spot('#8986d5', x, y, 3.5, 2.8)
    elif name == 'manowar':
        for i in [0, 1, 2, 3]:
            x = 8 + i * 4
            paint('#d297ff' if i == 1 else '#778bfc', f'M{x} 11C{x-7} 20 {x+9} 14 {x+5} 21C{x+2} 27 {x+9} 20 {x+12} {26-i}', 1.3)
        paint('#8b73f0', 'M2 12C6 4 13 7 18 2C23 5 26 2 33 12C30 17 7 17 2 12')
        paint('#7ed7ff', 'M2 12C13 6 25 13 33 12C29 18 8 18 2 12')
        paint('#f4afff', 'M6 8 13 6 18 2 25 5 29 8', 1.5)
        spot(ice, 11, 11, 8, 2)
    elif name == 'combjelly':
        spot('#96cada', 18, 14, 21, 26)
        spot('#455b78', 18, 14, 19, 24)
        colors = ['#ff8ab4', gold, '#79f5c6', '#69caff', '#dba1ff']
        for side in [-1, 1]:
            for i, offset in enumerate([4, 7, 8, 8, 7]):
                y = 4 + i * 4
                x = 18 + side * offset
                paint(colors[i], f'M{x} {y} {x+side*(2-i)} {y+3}', 1.6)
                paint(colors[i], f'M{18+side*3} {y} {18+side*3} {y+3}', 1.6)
    elif name == 'monarch':
        for side in [-1, 1]:
            group(f'translate(18 0) scale({side} 1)')
            paint(ink, 'M0 15C-8 10 -1 27 -13 25C-19 23 -15 17 -13 14C-17 10 -21 -2 -12 1C-6 3 -3 9 0 15')
            paint('#ff8625', 'M-1 14C-7 6 -11 4 -14 5C-13 14 -9 13 -1 14')
            paint('#ff9a30', 'M-2 15C-11 13 -14 18 -12 21C-8 25 -4 20 -2 15')
            paint(ink, 'M-3 14 -10 10 -14 10', 1.2)
            paint(ink, 'M-10 10 -9 6', 1)
            paint(ink, 'M-3 15 -12 19', 1.2)
            paint(ink, 'M-7 17 -7 22', 1)
            for x, y in [(-14, 3), (-16, 6), (-15, 10), (-14, 17), (-14, 21), (-11, 24), (-7, 23)]:
                spot(white, x, y, 1.6, 1.6)
            paint(grey, 'M0 10 -3 5', 1)
            end()
        spot(black, 18, 15, 3.5, 15)
    elif name == 'horseshoe':
        paint(sand, 'M20 15 36 26 19 18')
        paint('#967451', 'M11 16 23 7 23 11 27 10 26 14 29 14 25 17 26 20 22 20 21 23 18 21 17 24 14 21')
        paint('#b58d61', 'M10 25C0 22 0 11 6 6C11 1 20 2 26 4C19 9 12 16 10 25')
        paint(sand, 'M5 20C1 10 11 3 20 5', 1.6)
        paint('#77563e', 'M6 11 16 16 13 9')
        spot(black, 8, 16, 2, 3)
        spot(black, 14, 7, 3, 2)
    elif name == 'ghostcrab':
        for side in [-1, 1]:
            for i in [0, 1, 2]:
                paint('#e2aa6c', f'M{18+side*7} {16+i*2} {18+side*(15-i*2)} {15+i*3} {18+side*(17-i*2)} {20+i*3}', 1.7)
            x = 18 + side * 5
            paint(sand, f'M{x} 13 {x} 6', 3)
            spot(gold, x, 5, 5, 6)
            spot(ink, x, 4, 3.5, 4)
        paint(sand, 'M8 11 28 11 26 21 10 21')
        paint('#ffebbd', 'M9 12 27 12 23 16 13 16')
        paint('#f4b965', 'M11 16C2 18 0 10 2 3C5 9 6 9 9 5C11 9 7 12 11 16')
        paint(gold, 'M26 15C30 9 26 10 29 6C31 11 32 9 34 6C35 13 31 15 26 15')
    elif name == 'ray':
        paint(sand, 'M18 14C22 19 14 22 22 27', 1.1)
        paint('#87603f', 'M1 10 12 4C14 0 16 1 18 5C20 1 22 0 24 4L35 10C28 10 24 16 18 16C12 16 8 10 1 10')
        paint('#a87c56', 'M1 10 12 4 9 10 14 15')
        paint('#a87c56', 'M35 10 24 4 27 10 22 15')
        spot(ink, 13, 6, 2, 2)
        spot(ink, 23, 6, 2, 2)
    elif name == 'shark':
        paint(grey, 'M6 20C10 18 11 6 27 2C22 9 21 16 29 21')
        paint(ink, 'M15 9C17 6 22 3 27 2C25 5 24 7 24 10')
        paint(ice, 'M13 12C16 7 22 3 27 2L24 6 23 10', 0.9)
        wake()
    elif name in ('smallshark', 'dogfish'):
        spiny = name == "dogfish"
        paint(grey, 'M0 14C9 5 17 11 28 13L36 3 33 13 35 19 28 16C21 17 7 21 0 14')
        paint(white, 'M0 14C11 17 20 15 28 15C17 18 7 21 0 14')
        paint(grey, 'M11 11 16 3 18 11 23 13 26 8 27 14')
        paint(slate, 'M9 15 13 22 14 15')
        if spiny:
            paint(gold, 'M11 10 14 3', 1.3)
            paint(gold, 'M22 12 25 7', 1.3)
            for x in [10, 14, 18, 22, 25]:
                spot(white, x, 11 if x < 19 else 13, 2, 2)
        else:
            paint(grey, 'M17 17 20 20 20 16 22 16 25 19 25 16')
            for x in [8, 10, 12]:
                paint(slate, f'M{x} 12 {x-1} 15', 1)
        eye(5, 13)
        paint(ink, 'M3 16 7 16', 0.8)
    elif name == 'flounder':
        paint('#c99863', 'M1 14C7 1 19 1 29 11C35 9 35 19 29 17C20 27 7 26 1 14')
        paint('#896246', 'M1 14C9 4 21 6 30 14C20 22 8 23 1 14')
        for i in range(34):
            x, y = 9 + i * 13 % 19, 8 + i * 7 % 13
            spot(sand if i % 3 == 0 else '#5d4334', x, y, 1.6, 1.4)
        eye(7, 12)
        eye(7, 16)
    elif name == 'whiting':
        paint(slate, 'M9 11 14 1 16 9 18 5 26 11')
        fish('#9baab1', 5, grey, 35)
        paint(white, 'M3 16 3 21', 1.4)
        paint(ice, 'M9 10 14 1', 1.1)
    elif name == 'weakfish':
        paint(slate, 'M9 10 14 2 16 9 19 6 26 12')
        paint(gold, 'M17 17 21 23 25 16')
        fish('#a899b7', 7, gold, 33)
        for x in [9, 13, 17, 21]:
            spot(ink, x, 9, 2.3, 1.6)
            spot(ink, x + 2, 12, 2.3, 1.6)
            spot(ink, x + 4, 15, 2.3, 1.6)
        paint(gold, 'M8 14 15 17 10 19')
    elif name == 'stingray':
        paint(sand, 'M17 15C21 23 32 16 35 27', 1.4)
        paint('#9e907e', 'M1 16 11 2 26 6 18 19')
        paint(sand, 'M1 16 11 2 10 11 18 19')
        paint('#73685d', 'M11 2 10 11 22 18 17 9')
        paint(sand, 'M10 8 19 16', 1.4)
        eye(9, 7, sand)
        eye(15, 5, sand)
    elif name == 'mullet':
        paint(grey, 'M10 6 16 0 15 7')
        paint(grey, 'M20 10 26 6 24 13')
        paint(grey, 'M24 16 35 14 29 20 29 27 22 19')
        paint('#a7bcc7', 'M2 8C1 0 17 1 26 17C25 23 1 15 2 8')
        paint(white, 'M2 8C4 12 19 11 26 19C18 18 3 16 2 8')
        for y in [6, 8.5]:
            paint(slate, f'M10 {y}C17 {y+1} 20 {y+6} 24 {y+8}', 1)
        paint(slate, 'M9 10 13 16 14 11')
        eye(6, 7)
        paint(ice, 'M20 23 16 20', 1.4)
        paint('#84c5db', 'M7 25C12 23 18 27 26 25', 1.5)
    elif name == 'puffer':
        paint(gold, 'M23 14 35 8 33 14 35 20 23 16')
        paint('#b99656', 'M16 6 22 1 23 9')
        spot('#d1b26d', 16, 14, 25, 23)
        paint(white, 'M4 14C12 18 21 13 28 16C25 28 7 30 4 14')
        paint(white, 'M6 12 1 11 3 14 1 16 6 16')
        paint(ink, 'M2 14 5 14', 1)
        for x, y in [(14, 6), (19, 9), (24, 12), (13, 13), (17, 21), (22, 19), (10, 18)]:
            spot('#624837', x, y, 3, 3)
        paint(gold, 'M16 14 22 12 21 17')
        eye(8, 10)
    elif name == 'blackdrum':
        paint(grey, 'M7 10 11 2 15 6 18 3 27 12')
        fish('#a8b0b0', 9, grey, 34)
        for x, h in [(8, 7), (13, 8), (18, 6), (23, 4)]:
            paint(black, f'M{x} {14-h} {x+1} {14+h}', 2.7)
        for x in [3, 5, 7]:
            paint(white, f'M{x} 18.5 {x-0.5} 21', 1)
    elif name == 'reddrum':
        paint('#c67d56', 'M9 10 14 3 16 8 20 5 27 12')
        fish('#d38051', 7, '#c96844', 34, '#ffd6a1')
        spot(white, 26, 13, 6, 6)
        spot(ink, 26, 13, 4.6, 4.6)
    elif name == 'speckledtrout':
        paint(grey, 'M10 11 15 4 16 9 19 6 26 11')
        fish('#92abae', 5.5, '#9cb0bd', 34)
        for (x,y) in [(10,10),(14,8),(18,9),(22,10),(26,12),(12,13),(16,12),(20,13),(23,14),(33,10),(32,14),(34,17)]:
            spot(ink, x, y, 2, 2)
        paint(gold, 'M1 14 8 16 2 17')
    elif name == 'bluefish':
        paint('#6d9ca9', 'M10 10 15 4 16 9 20 5 26 12')
        fish('#3f9396', 6, '#68a8b8', 30)
        paint(ink, 'M0 14 11 16 0 20')
        paint(white, 'M1 14 9 15 8 17 6 15 4.5 17.5 3 15 2 17')
        paint(ice, 'M1 20 10 16', 1.5)
    elif name in ('spot', 'croaker'):
        spotted = name == "spot"
        paint('#b5976a', 'M8 10 14 3 16 8 19 5 26 12')
        fish('#c9b277' if spotted else '#b6987b', 7 if spotted else 6, '#c4a474', 32 if spotted else 35)
        for x in [12, 15, 18, 21]:
            if spotted:
                paint('#836d57', f'M{x} 9 {x+4} 16', 1)
            else:
                paint('#705244', f'M{x} 9C{x+4} 11 {x} 13 {x+4} 16', 1.1)
        if spotted:
            spot(ink, 10, 11, 4.6, 4.6)
        else:
            for x in [3, 5, 7]:
                paint(white, f'M{x} 17 {x-1} 20', 1)
    elif name == 'sheepshead':
        paint(grey, 'M7 9 10 2 12 5 14 1 16 5 19 2 20 6 23 4 26 12')
        fish('#c6cacc', 10, slate, 33)
        for x, h in [(8, 8), (12.5, 9), (17, 8), (21.5, 6), (26, 2)]:
            paint(black, f'M{x} {14-h} {x} {14+h}', 2.7)
        paint(ink, 'M0 14 7 15 5 19 0 19')
        paint(white, 'M1 14 3 14 3 17 1 17')
        paint(white, 'M3.7 14 6 15 6 17 3.7 17')
        paint(ice, 'M1 19 6 19', 1.3)
    elif name in ('spanish', 'kingmackerel'):
        king = name == "kingmackerel"
        paint(slate if king else '#41465b', 'M10 11 14 3 19 10')
        paint(slate, 'M19 11 23 6 26 12')
        fish('#5784a8' if king else '#61989b', 4 if king else 5, grey, 30)
        if king:
            paint(ink, 'M7 12 18 11 21 16 29 15', 1.4)
        else:
            for x in [10, 15, 20, 25]:
                spot('#ffc524', x, 12, 3.4, 2.6)
                if x < 25:
                    spot('#ffb31c', x + 2, 15.5, 3, 2.4)
    elif name == 'pompano':
        paint(gold, 'M12 9 22 1 21 6 26 11 24 18 23 26 16 22')
        fish('#a3bac4', 9, gold, 30, '#ffde79')
        paint(white, 'M1 14C8 15 17 11 27 14C13 15 4 20 1 14')
        paint(gold, 'M10 15 16 17 11 18')
    else:
        # Single-colour silhouettes for the broad kinds drawn with system glyphs on the Mac.
        silhouettes = {
            'bird': 'M1 8Q11 7 18 15Q25 7 35 8Q24 12 20 19L18 21 16 19Q12 12 1 8Z',
            'fish': 'M3 14Q13-2 25 11L33 6Q30 14 33 22L25 17Q13 30 3 14',
            'jellyfish': 'M5 14C5-4 31-4 31 14H5M9 14q-4 5 1 12l2-1q-4-5 0-11M16 14q-3 7 2 13l2-1q-4-5 0-12M24 14q-3 7 3 11l2-1q-4-5-1-10',
            'shell': 'M14 26L4 12Q0 5 9 6Q12 0 18 4Q24 0 27 6Q36 5 32 12L22 26Z',
            'butterfly': 'M18 12Q2-7 4 8Q4 13 9 15Q3 30 18 20Q33 30 27 15Q32 13 32 8Q34-7 18 12',
            'crab': 'M8 13L3 11 2 4 6 8 9 4 8 10Q18 6 28 10L27 4 30 8 34 4 33 11 28 13L35 15 28 16 34 21 26 18 29 25 22 20H14L7 25 10 18 2 21 8 16 1 15Z',
        }
        paint('#cfeaf5', silhouettes['fish' if name == 'leaper' else name], alpha=0.8)
    return ''.join(out)


def compact(scene, width):
    """Readings for a short screen, after alerts and before the tide chart."""
    air, wind = scene['air'], scene['wind'].get('text', '')
    tide, waves = scene['tide'], scene['waves']
    temp, detail = air.get('text', ''), air.get('detail', '')
    now = ' · '.join(filter(None, (temp, wind)))
    if temp and wind and len(now) * 8 + len(detail) * 7 > width:
        yield dict(text=temp, detail=detail)
        yield dict(text=wind)
    elif now or detail:
        yield dict(text=now, detail=detail)
    if tide:
        yield dict(text=tide_caption(tide), detail=tide.get('level', ''))
        if tide.get('until') or tide.get('station'):
            yield dict(text=tide.get('until', ''), detail=tide.get('station', ''))
    if waves.get('text') or waves.get('every'):
        yield dict(text='model seas ' + ' · '.join(filter(None, (waves.get('text'), waves.get('every')))))
    if (water := scene.get('water_c')) is not None:
        yield dict(text=f'Modelled water {water:.0f}°C' + (' · cold water' if water <= 15 else ''))


def card(data, x, y, width, bottom, now=None, screen=0):
    """(svg, height) of one card from y down, no further than bottom."""
    inner = width - 2 * PAD
    out, at = [], y + PAD
    rows = draw_rows(data['rows'], x + PAD, inner, now)
    scene, title = data.get('scene'), data.get('title', '')
    if scene is not None:
        head = clamp(screen * 0.35, 424, 600)
        alerts = next((i for i, row in enumerate(rows) if not row.alert), len(rows))
        needed = max([alerts] + [i + 1 for i, row in enumerate(rows) if row.tide])
        top = at if alerts else y
        room = bottom - top - PAD
        if screen < 800 or width < 400 or head + sum(row.height for row in rows[:needed]) + LINE > room:
            leads = any(row.lead for row in rows)
            rows[alerts:alerts] = draw_rows(list(compact(scene, inner)), x + PAD, inner, now, leads)
            scene = None
        else:
            if bottom == screen and y == 0:
                head = max(head, room - sum(row.height for row in rows))
            at = top
            for row in rows[:alerts]:
                out.append(row.at(at))
                at += row.height
            rows = rows[alerts:]
            art = Beach(scene, width, head - 10, f'b{int(x)}-{int(y)}-')
            out.append(f'<g transform="translate({x} {at})">' + art.draw(title) + '</g>')
            at += head
    if scene is None:
        if not rows and not title and not data.get('detail'):
            title = 'No data'
        out.append(label(x + PAD, at + 13, title, inner * 0.7, 14, bold=True))
        at += 24
    out.append(label(x + width - PAD, y + PAD + 13, data.get('detail') or '', inner * 0.3, 11,
                     COLORS.get(data.get('color'), DIM), end=True))
    excess = at + sum(row.height for row in rows) + PAD - bottom
    for i in reversed(range(len(rows))):
        if excess <= 0:
            break
        if rows[i].spare:
            excess -= rows.pop(i).height
    for number, row in enumerate(rows):
        if at + row.height > bottom - PAD - (LINE if number + 1 < len(rows) else 0):
            out.append(label(x + PAD, at + 14, f'{len(rows) - number} more', inner, 11, DIM))
            at += LINE
            break
        out.append(row.at(at))
        at += row.height
    height = at + PAD - y
    return box(x, y, width, height, CARD, 10) + ''.join(out), height


def render(board, width, height, scale=1.0):
    now = time.time()
    cards = read_board(board, now)
    numbers = [c['column'] for c in cards]
    if any(c.get('scene') is not None for c in cards):
        # As on the Mac, put the two lists together on narrow screens so the beach has room.
        right = 420
        side = min(max(clamp(width * 0.27, 420, 660), width - right - 1050 - 2 * GAP), width - GAP - 200)
        middle = width - side - right - 2 * GAP
        if middle < 600:
            numbers = [min(number, 2) for number in numbers]
            middle = width - side - GAP
        elif 2 not in numbers:
            side = width - right - GAP
    else:
        limit = width if max(numbers) == 1 else (width - 200) / 2 - GAP
        side = right = min(max(width * 0.27, 320), 660, limit)
        middle = max(width - 2 * side - 2 * GAP, 200)
    columns = {1: (0, side), 2: (side + GAP, middle), 3: (width - right, right)}
    ends = {1: 0, 2: 0, 3: 0}
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
           f'viewBox="0 0 {width} {height}" font-family="{FONT}">']
    for index, (data, number) in enumerate(zip(cards, numbers)):
        x, across = columns[number]
        y = ends[number]
        if height - y < 4 * LINE:
            continue  # no room for its title and a row
        below = sum(card(later, x, 0, across, height, now)[1] + GAP
                    for later, column in zip(cards[index + 1:], numbers[index + 1:]) if column == number)
        bottom = max(height - below, y + (height - y) // 3)  # never less than a third of what is left
        drawn, used = card(data, x, y, across, bottom, now, height)
        out.append(drawn)
        ends[number] = y + used + GAP
    out.append('</svg>')
    return ''.join(out)
