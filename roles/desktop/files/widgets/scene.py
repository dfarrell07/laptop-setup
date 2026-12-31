"""The board collect.py writes, drawn as SVG: three columns as on the Mac (the beach, what waits on the owner, the
agents with their tokens and the forecast).

render(board, width, height, scale) -> str. Sizes are logical pixels; the caller scales the picture, so scale changes
nothing here. What does not fit a column is left out, and the column says how much.
"""
from xml.sax.saxutils import escape

PLAIN, DIM, TRACK, CARD, SKY, SEA = '#cdd6f4', '#a6adc8', '#45475a', '#181825', '#1e2a4a', '#74c7ec'
COLORS = {'dim': '#9399b2', 'good': '#a6e3a1', 'warn': '#f9e2af', 'bad': '#f38ba8', 'low': '#cba6f7'}
PAD, GAP, LINE = 14, 14, 20
FONT = 'DejaVu Sans'


def fit(text, size, width):
    """The text on one line in width, cut with an ellipsis; an estimate, as there is no font to measure with."""
    room = max(int(width / (size * 0.6)), 0)
    text = ' '.join(str(text).split())
    if len(text) <= room:
        return text
    return text[:room - 1] + '…' if room > 1 else ''


def label(x, y, text, width, size=13, color=PLAIN, end=False, bold=False):
    """text with its baseline at y; end: it ends at x instead of starting there."""
    shown = fit(text, size, width)
    if not shown:
        return ''
    # XML allows no control characters, surrogates or U+FFFE/F, and an event's or an agent's name may carry one
    shown = escape(''.join(c for c in shown if ' ' <= c < '\ud800' or '\udfff' < c < '\ufffe' or c > '\uffff'))
    extra = (' text-anchor="end"' if end else '') + (' font-weight="bold"' if bold else '')
    return f'<text x="{x:.1f}" y="{y:.1f}" font-size="{size}" fill="{color}"{extra}>{shown}</text>'


def box(x, y, width, height, fill, radius=0):
    return (f'<rect x="{x:.1f}" y="{y:.1f}" width="{max(width, 0):.1f}" height="{max(height, 0):.1f}" rx="{radius}" '
            f'fill="{fill}"/>')


def line(points, color, width=1.5, dash=''):
    if len(points) < 2:
        return ''
    path = ' '.join(f'{x:.1f},{y:.1f}' for x, y in points)
    dashed = f' stroke-dasharray="{dash}"' if dash else ''
    return f'<polyline points="{path}" fill="none" stroke="{color}" stroke-width="{width}"{dashed}/>'


def dot(x, y, radius, color):
    return f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{radius}" fill="{color}"/>'


def chart(data, x, y, width, height, now=None):
    """The runs of a chart over its span, with what is marked on it."""
    start, end, low, high = data['start'], data['end'], data['low'], data['high']
    if end <= start:
        return ''
    top, bottom = y + 16, y + height - 30  # under it the lower labels and the hours

    def place(at, value):
        return (x + width * min(max((at - start) / (end - start), 0), 1),
                bottom - (bottom - top) * min(max((value - low) / ((high - low) or 1), 0), 1))

    out = [line([place(*p[:2]) for p in run], SEA, 2) for run in data['runs']]
    if now is not None and start <= now <= end:
        px = place(now, low)[0]
        out += [line([(px, top), (px, bottom)], PLAIN, 1, '2,3'), label(px + 3, top + 8, 'now', 30, 10)]
    for mark in data['marks']:
        px, py = place(mark['at'], mark['value'])
        if mark['text'].endswith('°') and mark.get('detail'):  # a forecast point: its hour goes on the axis
            out += [dot(px, py, 2.5, SEA), label(px - 8, py - 6, mark['text'], 30, 11),
                    label(px - 8, y + height - 3, mark['detail'], 30, 10, DIM)]
            continue
        text = f'{mark["text"]} {mark.get("detail") or ""}'
        half = len(text) * 11 * 0.3
        middle = min(max(px, x + half), x + width - half)
        under = mark['value'] < (low + high) / 2
        out += [dot(px, py, 2.5, SEA), label(middle - half, py + 14 if under else py - 6, text, width, 11, DIM)]
    return ''.join(out)


def headed(row):
    """Whether a row has a line of words; a chart or the list of days alone has none."""
    return any(row.get(key) for key in ('name', 'text', 'detail', 'lead'))


def height_of(row):
    """How much of a column a row takes."""
    total = LINE if headed(row) else 0
    if row.get('chart'):
        total += 90
    if row.get('left') is not None:
        total += 8
    if row.get('season'):
        total += 16
    if row.get('note'):
        total += 15
    total += 18 * len(row.get('days') or [])
    return total + sum(height_of(inner) for inner in row.get('body') or [])


def draw_row(row, x, y, width, now=None, leads=False):
    color = COLORS.get(row.get('color'), PLAIN)
    name = row.get('name') or row.get('text') or ''
    detail = row.get('detail') or ''
    if row.get('name') and row.get('text'):
        detail = f'{row["text"]}  {detail}'.strip()
    lead = row.get('lead') or ''
    if lead:  # the kind: root, YubiKey, browser, in person
        lead = 'in person' if lead.startswith('in person') else lead.split()[0].rstrip(',')
    start = x + (56 if leads else 0)  # one column for every name of a list that has kinds
    right = min(len(str(detail)) * 11 * 0.6, width * 0.55)
    base = y + 14
    out = [label(x, base, lead, 52, 10, DIM), label(start, base, name, x + width - start - right - 8, 13, color),
           label(x + width, base, detail, right, 11, DIM, end=True)]
    y += LINE if headed(row) else 0
    if row.get('left') is not None:
        share = min(max(row['left'], 0), 1)
        out += [box(x, y, width, 4, TRACK, 2), box(x, y, width * share, 4, COLORS.get(row.get('color'), SEA), 2)]
        if row.get('target') is not None:
            out.append(box(x + width * min(max(row['target'], 0), 1) - 1, y - 2, 2, 8, PLAIN))
        y += 8
    season = row.get('season')
    if season:  # a chance now between the year's lowest and highest, in percent
        low, high = season['low'], season['high']
        left, span = x + 44, width - 130
        at = min(max((season['now'] - low) / ((high - low) or 1), 0), 1)
        out += [label(left - 6, y + 11, season['least'], 40, 11, DIM, end=True), box(left, y + 6, span, 2, TRACK),
                dot(left + span * at, y + 7, 4, COLORS['good']), label(left + span + 6, y + 11, season['most'], 36, 11, DIM),
                label(x + width, y + 11, season['text'], 40, 11, PLAIN, end=True, bold=True)]
        y += 16
    if row.get('note'):
        out.append(label(start, y + 11, row['note'], x + width - start, 11, DIM))
        y += 15
    for day in row.get('days') or []:
        out += [label(x, y + 13, day['name'], 80, 13),
                label(x + width, y + 13, f'{day["low"]:.0f}° to {day["high"]:.0f}°', 120, 11, DIM, end=True)]
        y += 18
    if row.get('chart'):
        out.append(chart(row['chart'], x, y, width, 90, now))
        y += 90
    for inner in row.get('body') or []:
        out.append(draw_row(inner, x + 10, y, width - 10, now))
        y += height_of(inner)
    return ''.join(out)


def sky(scene, x, y, width):
    """The sky over the sea, facing the water: the sun and the moon where they stand, then what is read off it."""
    height, horizon = 150, y + 112

    def place(bearing, up):  # straight ahead in the middle, 100 degrees to each side; the zenith at the top
        return (x + width * (0.5 + bearing / 200), horizon - 100 * min(max(up, 0), 90) / 90)

    out = [box(x, y, width, height, SKY, 8), box(x, horizon, width, height - (horizon - y), '#14324a')]
    for key, color, radius in (('sun', '#f9e2af', 9), ('moon', '#cdd6f4', 7)):
        body = scene.get(key)
        if not body:
            continue
        for part, dash in (('past', ''), ('ahead', '2,4')):
            for run in body.get(part) or []:
                points = [place(b, u) for b, u in run if -100 <= b <= 100]
                out.append(line(points, color, 1, dash))
        if not body['below'] and -100 <= body['bearing'] <= 100:
            out.append(dot(*place(body['bearing'], body['up']), radius, color))
    air, wind = scene.get('air') or {}, scene.get('wind') or {}
    out += [label(x + width - 10, y + 36, air.get('text', ''), 120, 30, PLAIN, end=True, bold=True),
            label(x + 10, y + 20, air.get('detail', ''), width - 140, 11, PLAIN),
            label(x + 10, y + 36, wind.get('text', ''), width - 140, 11, PLAIN)]
    for number, key in enumerate(('sun', 'moon')):
        said = (scene.get(key) or {}).get('text') or ''
        for event in ('sunrise ', 'sunset ', 'moonrise ', 'moonset '):
            if said.startswith(event) and said[len(event):][:1].isdigit():
                said = event + 'in ' + said[len(event):]
        out.append(label(x + 10, y + 54 + 14 * number, said, width / 2, 11, DIM))
    tide, waves = scene.get('tide') or {}, scene.get('waves') or {}
    read = []
    if tide:
        station = f'predicted at {tide["station"]}' if tide.get('station') else None
        read.append(f'Tide {tide["level"]}, {tide["until"]}')
        read.append(' · '.join(v for v in (tide['togo'], station) if v))
    if waves:
        length = f'wavelength {waves["length"]}' if waves.get('length') else None
        read.append('Waves ' + ', '.join(str(v) for v in (waves.get('text'), waves.get('every'), length) if v))
    if scene.get('water_c') is not None:
        read.append(f'Water {scene["water_c"]:.0f}°C')
    for number, text in enumerate(read):
        out.append(label(x + 4, y + height + 16 + LINE * number, text, width - 8, 13))
    return ''.join(out), height + 6 + LINE * len(read)


def card(data, x, y, width, bottom, now=None):
    """(svg, height) of one card from y down, no further than bottom."""
    inner = width - 2 * PAD
    out, at = [], y + PAD
    out += [label(x + PAD, at + 13, data.get('title', ''), inner * 0.7, 14, bold=True),
            label(x + width - PAD, at + 13, data.get('detail') or '', inner * 0.3, 11,
                  COLORS.get(data.get('color'), DIM), end=True)]
    at += 24
    if data.get('scene'):
        drawn, used = sky(data['scene'], x + PAD, at, inner)
        out.append(drawn)
        at += used
    rows = data.get('rows') or []
    leads = any(row.get('lead') for row in rows)
    for number, row in enumerate(rows):
        need = height_of(row)
        if at + need > bottom - PAD - (LINE if number + 1 < len(rows) else 0):
            out.append(label(x + PAD, at + 14, f'{len(rows) - number} more', inner, 11, DIM))
            at += LINE
            break
        out.append(draw_row(row, x + PAD, at, inner, now, leads))
        at += need
    height = at + PAD - y
    return box(x, y, width, height, CARD, 10) + ''.join(out), height


def render(board, width, height, scale=1.0):
    cards = board.get('cards') or []
    side = min(max(width * 0.27, 320), 660, (width - 200) / 2 - GAP)
    middle = max(width - 2 * side - 2 * GAP, 200)
    columns = {1: (0, side), 2: (side + GAP, middle), 3: (side + middle + 2 * GAP, side)}
    ends = {1: 0, 2: 0, 3: 0}
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
           f'viewBox="0 0 {width} {height}" font-family="{FONT}">']
    numbers = [c.get('column') if c.get('column') in (2, 3) else 1 for c in cards]
    for index, (data, number) in enumerate(zip(cards, numbers)):
        x, across = columns[number]
        y = ends[number]
        if height - y < 4 * LINE:
            continue  # no room for its title and a row
        below = sum(card(later, x, 0, across, height, board.get('generated'))[1] + GAP
                    for later, column in zip(cards[index + 1:], numbers[index + 1:]) if column == number)
        bottom = max(height - below, y + (height - y) // 3)  # never less than a third of what is left
        drawn, used = card(data, x, y, across, bottom, board.get('generated'))
        out.append(drawn)
        ends[number] = y + used + GAP
    out.append('</svg>')
    return ''.join(out)
