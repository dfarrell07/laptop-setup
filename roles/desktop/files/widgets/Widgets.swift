// macOS desktop widgets: cards at the desktop's window level, under every window (AeroSpace does not manage them and
// clicks pass through). collect.py writes what they show; this only runs it and draws the file.
// Usage: desktop-widgets PYTHON collect.py CONFIG.json OUT.json
import AppKit

struct Mark: Decodable {
    let at: Double; let value: Double; let text: String; let detail: String?; let icon: String?
}
struct Chart: Decodable {
    let kind: String; let start: Double; let end: Double; let low: Double; let high: Double
    let runs: [[[Double]]]; let marks: [Mark]
}
// a coming day of the forecast
struct Day: Decodable { let name: String; let icon: String; let low: Double; let high: Double }
// a chance now (percent) between the lowest and the highest of the year; trend: 1 it rises, -1 it falls
struct Season: Decodable { let now: Double, low: Double, high: Double; let text: String, least: String, most: String; let trend: Int }
struct Until: Decodable { let text: String; let binds: Bool }
struct Row: Decodable {
    var blocked: Bool?
    let text: String
    var detail: String?, color: String?, icon: String?, left: Double?, target: Double?, days: [Day]?, chart: Chart?
    var legend: [[String]]?, body: [Row]?
    var lead: String?, name: String?, gap: Double?  // a list row
    var note: String?, season: Season?, times: [Until]?, spare: Bool?
    var columns: [String]?  // over a list of seasons: low, the line, high, now
    var tall: Bool?  // ours, where there is room: a list's text on as many lines as it needs, an animal's note under it
}
// What collect.py knows of the beach now. What is missing was not known, and is not drawn.
// The sun or the moon: degrees up and from straight ahead (negative: to the left); its path over the sky behind and before it
struct Body: Decodable {
    let up: Double, bearing: Double; let below: Bool
    let text: String?, lit: Double?, limb: Double?, rise: Double?, past: [[[Double]]]?, ahead: [[[Double]]]?
}
struct Air: Decodable { let text: String; let detail: String; let cloud: Double; let kind: String; let heavy: Bool }
// toward: 0 out to sea; side: from the ocean, from behind the beach or along it
struct Wind: Decodable { let speed: Double; let text: String; let toward: Double?; let side: String?, title: String?, behind: String? }
struct Waves: Decodable { let height: Double; let period: Double; let text: String; let every: String?, length: String?, depth: String? }
struct Tide: Decodable {
    let height: Double, low: Double, high: Double, from: Double, to: Double; let rising: Bool
    let top: String, bottom: String, level: String, togo: String, until: String
}
struct Scene: Decodable {
    var sun: Body?, moon: Body?, air: Air?, wind: Wind?, waves: Waves?, water_c: Double?
    var tide: Tide?, life: [String]?, faces: Double?
}
// color: that of the detail
struct Card: Decodable { let title: String; var rows: [Row]; let column: Int?; var detail: String?, color: String?; var scene: Scene?; var bare: Bool? }
struct Board: Decodable { let generated: Double?; let cards: [Card] }
struct Config: Decodable { let bar_height: CGFloat? }

func rgb(_ hex: UInt32, _ alpha: CGFloat = 1) -> NSColor {
    NSColor(srgbRed: CGFloat(hex >> 16 & 0xff) / 255, green: CGFloat(hex >> 8 & 0xff) / 255,
            blue: CGFloat(hex & 0xff) / 255, alpha: alpha)
}
let colors = ["dim": rgb(0x9399b2), "good": rgb(0xa6e3a1), "warn": rgb(0xf9e2af), "bad": rgb(0xf38ba8),
              "low": rgb(0xcba6f7)]
let plain = rgb(0xcdd6f4), dim = rgb(0xa6adc8), track = rgb(0x45475a)  // dim: subtext, still to be read
// what a temperature looks like, from -7 °C to 38 °C
let heat = NSGradient(colors: [0x89b4fa, 0x74c7ec, 0x94e2d5, 0xa6e3a1, 0xf9e2af, 0xfab387, 0xf38ba8].map { rgb($0) })!
func warmth(_ degrees: Double) -> NSColor {
    heat.interpolatedColor(atLocation: CGFloat(min(max((degrees + 7) / 45, 0), 1)))
}

// The only sizes of type here: one headline (the temperature), titles, what is read, and what stands beside it
enum Type: CGFloat { case headline = 34, title = 14, body = 13, small = 11 }

// Draws three columns: the weather, what waits on the owner from top to bottom, and the agents with their tokens. On a
// screen too narrow for three, the agents' cards go under what waits, and share the height.
final class BoardView: NSView {
    var board = Board(generated: 0, cards: [])  // 0: nothing read yet
    let narrow: CGFloat = 420, wide: CGFloat = 1050, gap: CGFloat = 14, pad: CGFloat = 14, line: CGFloat = 20
    // the beach has the room a wide screen leaves beside the lists
    var scenic: CGFloat { min(max(bounds.width * 0.27, narrow), 660) }
    override var isFlipped: Bool { true }

    func text(_ s: String, _ rect: NSRect, _ type: Type, _ color: NSColor, bold: Bool = false,
              align: NSTextAlignment = .left, mono: Bool = false, wrap: Bool = false) {
        let style = NSMutableParagraphStyle(), size = type.rawValue
        style.alignment = align
        style.lineBreakMode = wrap ? .byWordWrapping : .byTruncatingTail
        let font = mono ? NSFont(name: "DejaVuSansMono", size: size) ?? .monospacedSystemFont(ofSize: size, weight: .regular)
            : .monospacedDigitSystemFont(ofSize: size, weight: bold ? .semibold : .regular)
        (s as NSString).draw(with: rect, options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine],
                             attributes: [.font: font, .foregroundColor: color, .paragraphStyle: style])
    }

    func size(_ s: String, _ type: Type, in width: CGFloat = 10000) -> NSSize {
        (s as NSString).boundingRect(with: NSSize(width: width, height: 10000), options: .usesLineFragmentOrigin, attributes:
            [.font: NSFont.monospacedDigitSystemFont(ofSize: type.rawValue, weight: .regular)]).size
    }

    // the height of a text on as many lines as it needs, up to most
    func wrapped(_ s: String, _ type: Type, _ width: CGFloat, most: CGFloat = 3) -> CGFloat {
        ceil(min(size(s, type, in: width).height, size("x", type).height * most)) + 1
    }

    // where a list's name and text start
    func columns(_ width: CGFloat) -> (name: CGFloat, text: CGFloat) { width > 700 ? (144, 400) : (138, 330) }

    func height(_ row: Row, _ width: CGFloat) -> CGFloat {
        if row.name != nil {
            let lines = row.tall == true ? wrapped(row.text, .body, width - columns(width).text) + 9 : 22
            return lines + CGFloat(row.gap ?? 0) * (row.tall == true ? 1.6 : 1)
        }
        if let body = row.body { return body.reduce(30) { $0 + wrapped($1.text, .body, width) + 2 } }
        if row.days != nil { return 56 }
        if let chart = row.chart { return chart.kind == "sea" ? 108 : 62 }
        if let legend = row.legend { return CGFloat(places(legend, width).last!.y) + 28 }
        if row.season != nil { return row.tall == true ? 37 : 21 }
        if row.columns != nil { return line + 15 }
        return row.left != nil ? 36 : line
    }

    // where each part of a legend goes, on as many lines as they need
    func places(_ legend: [[String]], _ width: CGFloat) -> [NSPoint] {
        var x: CGFloat = 0, y: CGFloat = 0
        return legend.map { item in
            let wide = size(item[1], .small).width + (item[0].isEmpty ? 0 : 20)
            if x > 0 && x + wide > width { (x, y) = (0, y + 16) }
            defer { x += wide + 14 }
            return NSPoint(x: x, y: y)
        }
    }

    // an SF Symbol centered in rect, in the color given or its own colors, or in ours when it has none (it would be black)
    func icon(_ name: String, _ rect: NSRect, _ size: CGFloat, color: NSColor? = nil) {
        let known = ["moon.stars.fill": [rgb(0xf9e2af), plain], 
                    "lock.fill": [dim], "key.fill": [dim], "globe": [dim], "hand.raised.fill": [dim],
                    "arrow.triangle.pull": [dim]]
        let ours = color.map { [$0] } ?? known[name]
        let style = NSImage.SymbolConfiguration(pointSize: size, weight: .regular)
            .applying(ours.map { .init(paletteColors: $0) } ?? .preferringMulticolor())
        guard let image = NSImage(systemSymbolName: name, accessibilityDescription: nil)?.withSymbolConfiguration(style)
        else { return }
        let at = NSRect(x: rect.midX - image.size.width / 2, y: rect.midY - image.size.height / 2,
                        width: image.size.width, height: image.size.height)
        image.draw(in: at, from: .zero, operation: .sourceOver, fraction: 1, respectFlipped: true, hints: nil)
    }

    // a blocked meter: diagonal stripes over whatever color its state has
    func hatch(_ rect: NSRect) {
        NSGraphicsContext.saveGraphicsState()
        bar(rect).addClip()
        rgb(0x11111b, 0.6).setStroke()
        let stripes = NSBezierPath()
        stripes.lineWidth = 2.5
        for x in stride(from: rect.minX - rect.height, to: rect.maxX, by: 6) {
            stripes.move(to: NSPoint(x: x, y: rect.maxY))
            stripes.line(to: NSPoint(x: x + rect.height, y: rect.minY))
        }
        stripes.stroke()
        NSGraphicsContext.restoreGraphicsState()
    }

    func bar(_ rect: NSRect) -> NSBezierPath {
        NSBezierPath(roundedRect: rect, xRadius: rect.height / 2, yRadius: rect.height / 2)
    }

    // The points as a line in plot (the lowest value at its bottom): "heat" colors it by temperature,
    // "sea" is the tide with a line at now and the next turns marked.
    func draw(_ chart: Chart, _ rect: NSRect) {
        let heat = chart.kind == "heat", sea = chart.kind == "sea"
        // a board that is wrong draws less, never stops the viewer
        guard chart.end > chart.start else { return }
        let runs = chart.runs.map { $0.filter { $0.count > 1 } }.filter { !$0.isEmpty }
        let plot = heat ? NSRect(x: rect.minX + 10, y: rect.minY + 16, width: rect.width - 20, height: rect.height - 16 - 14)
            : NSRect(x: rect.minX, y: rect.minY + 18, width: rect.width, height: rect.height - 18 - 38)
        func at(_ time: Double, _ value: Double) -> NSPoint {
            let up = chart.high > chart.low ? (value - chart.low) / (chart.high - chart.low) : 0.5
            return NSPoint(x: plot.minX + plot.width * CGFloat((time - chart.start) / (chart.end - chart.start)),
                           y: plot.maxY - plot.height * CGFloat(up))
        }
        func curve(_ run: [[Double]], _ width: CGFloat) -> NSBezierPath {
            let path = NSBezierPath()
            path.lineWidth = width
            path.lineJoinStyle = .round
            path.move(to: at(run[0][0], run[0][1]))
            run.dropFirst().forEach { path.line(to: at($0[0], $0[1])) }
            return path
        }
        let now = Date().timeIntervalSince1970, ink = sea ? rgb(0x89dceb) : plain
        NSGraphicsContext.saveGraphicsState()
        NSBezierPath(rect: rect.insetBy(dx: heat ? -8 : 0, dy: -4)).addClip()
        for run in runs where run.count > 1 {
            let line = curve(run, 2), under = line.copy() as! NSBezierPath, foot = heat ? plot.maxY + 6 : plot.maxY
            under.line(to: NSPoint(x: at(run.last![0], 0).x, y: foot))
            under.line(to: NSPoint(x: at(run[0][0], 0).x, y: foot))
            if sea {
                NSGradient(starting: ink.withAlphaComponent(0.22), ending: ink.withAlphaComponent(0))!.draw(in: under, angle: 90)
                ink.setStroke()
                line.stroke()
            }
            for (a, b) in zip(run, run.dropFirst()) where heat {
                let piece = curve([a, b], 1.6)
                piece.lineCapStyle = .round
                warmth((a[1] + b[1]) / 2).setStroke()
                piece.stroke()
            }
        }
        NSGraphicsContext.restoreGraphicsState()
        let here = at(now, 0).x
        if sea && now < chart.end {
            plain.withAlphaComponent(0.55).setFill()
            NSRect(x: here - 0.5, y: rect.minY + 16, width: 1, height: plot.maxY - rect.minY - 16).fill()
            text("now", NSRect(x: here - 20, y: rect.minY, width: 40, height: 15), .small, plain, align: .center)
            for run in runs {
                for (a, b) in zip(run, run.dropFirst()) where a[0] <= now && now < b[0] {
                    let spot = at(now, a[1] + (b[1] - a[1]) * (now - a[0]) / (b[0] - a[0]))
                    plain.setFill()
                    NSBezierPath(ovalIn: NSRect(x: spot.x - 3.5, y: spot.y - 3.5, width: 7, height: 7)).fill()
                }
            }
        }
        var taken = NSRect.zero  // where the text before stands
        for mark in chart.marks {
            let point = at(mark.at, mark.value)
            if !heat {  // under the chart, all in one row
                if mark.at < now { continue }
                ink.setFill()
                NSBezierPath(ovalIn: NSRect(x: point.x - 2.5, y: point.y - 2.5, width: 5, height: 5)).fill()
                let slot = NSRect(x: min(max(point.x - 38, rect.minX - 4), rect.maxX - 72), y: rect.maxY - 30, width: 76, height: 15)
                if slot.intersects(taken) { continue }
                taken = slot
                text(mark.text, slot, .small, plain, bold: true, align: .center)
                text(mark.detail ?? "", slot.offsetBy(dx: 0, dy: 15), .small, dim, align: .center)
                continue
            }
            // the hour every six, and the temperature where the curve turns: the warmest and the coldest
            let slot = NSRect(x: min(max(point.x - 18, rect.minX), rect.maxX - 36), y: 0, width: 36, height: 14)
            if let hour = mark.detail.flatMap({ Int($0) }), hour % 6 == 0 {
                text(mark.detail ?? "", slot.offsetBy(dx: 0, dy: rect.maxY - 11), .small, dim, align: .center)
            }
            if mark.value == chart.marks.map(\.value).max() || mark.value == chart.marks.map(\.value).min() {
                let spot = slot.offsetBy(dx: 0, dy: point.y - 17)
                if taken.intersects(spot) { continue }
                taken = spot
                text(mark.text, spot, .small, plain, align: .center)
            }
        }
    }

    func draw(_ row: Row, _ rect: NSRect) {
        let color = row.color.flatMap { colors[$0] } ?? plain
        let detail = row.detail ?? ""
        if let name = row.name {  // a list: what it is under (once per group), its name, a few words
            let tall = row.tall == true, y = rect.minY + CGFloat(row.gap ?? 0) * (tall ? 1.6 : 1), at = columns(rect.width)
            if let symbol = row.icon { icon(symbol, NSRect(x: rect.minX, y: y + 1, width: 16, height: 16), 11) }
            text(row.lead ?? "", NSRect(x: rect.minX + 24, y: y, width: at.name - 24, height: 18), .body, plain)
            text(name, NSRect(x: rect.minX + at.name, y: y + 1, width: at.text - at.name - 12, height: 18), .small, color, mono: true)
            text(row.text, NSRect(x: rect.minX + at.text, y: y + (tall ? 0 : 1), width: rect.width - at.text, height: rect.maxY - y),
                 .body, row.color == nil ? dim : color, wrap: tall)
        } else if let body = row.body {  // a heading and what it says under it
            text(row.text, NSRect(x: rect.minX, y: rect.minY, width: rect.width - 70, height: line), .body, color, bold: true)
            let beside = min(size(row.text, .body).width * 1.06 + 12, rect.width - 60)  // bold is wider
            text(detail, NSRect(x: rect.minX + beside, y: rect.minY + 1, width: 60, height: line), .small, dim)
            var y = rect.minY + 20
            for part in body {
                let high = wrapped(part.text, .body, rect.width)
                text(part.text, NSRect(x: rect.minX, y: y, width: rect.width, height: high), .body,
                     part.color.flatMap { colors[$0] } ?? plain, wrap: true)
                y += high + 2
            }
        } else if let legend = row.legend {
            for (item, at) in zip(legend, places(legend, rect.width)) {
                let spot = NSPoint(x: rect.minX + at.x, y: rect.minY + at.y)
                (item[0] == "tick" ? plain : item[0] == "dim" ? track : colors[item[0]] ?? plain).setFill()
                if item[0].isEmpty {
                    text(item[1], NSRect(x: spot.x, y: spot.y, width: rect.width, height: 15), .small, dim)
                    continue
                }
                let swatch = NSRect(x: spot.x, y: spot.y + 4, width: 14, height: 6)
                if item[0] == "tick" { NSRect(x: spot.x + 6, y: spot.y + 1, width: 2, height: 11).fill() }
                else if item[0] == "blocked" { rgb(0x9399b2).setFill(); bar(swatch).fill(); hatch(swatch) }
                else { bar(swatch).fill() }
                text(item[1], NSRect(x: spot.x + 19, y: spot.y, width: 300, height: 15), .small, dim)
            }
        } else if let days = row.days {  // side by side: the day, its sky, the high over the low
            let each = rect.width / CGFloat(max(days.count, 1))
            for (i, day) in days.enumerated() {
                let x = rect.minX + each * CGFloat(i)
                text(day.name, NSRect(x: x, y: rect.minY, width: each, height: 15), .small, dim, align: .center)
                icon(day.icon, NSRect(x: x, y: rect.minY + 16, width: each, height: 18), 13)
                text(String(format: "%.0f\u{b0}", day.high), NSRect(x: x, y: rect.minY + 37, width: each / 2 - 1, height: 16), .small,
                     plain, align: .right)
                text(String(format: "%.0f\u{b0}", day.low), NSRect(x: x + each / 2 + 3, y: rect.minY + 37, width: each / 2 - 3, height: 16),
                     .small, dim)
            }
        } else if let season = row.season {
            draw(season, row, rect)
        } else if let note = row.note {  // an account: its name and what is left, and in the corner when it is back
            var end = rect.maxX
            for (i, time) in (row.times ?? []).enumerated().reversed() {
                let wide = ceil(size(time.text, .body).width * 1.06) + 1
                text(time.text, NSRect(x: end - wide, y: rect.minY, width: wide + 1, height: line), .body, time.binds ? plain : dim, bold: time.binds,
                     align: .right)
                end -= wide + 14
                if i > 0 { text("\u{b7}", NSRect(x: end, y: rect.minY, width: 14, height: line), .body, dim, align: .center) }
            }
            let wide = ceil(size(row.text, .body).width * 1.06) + 9
            text(row.text, NSRect(x: rect.minX, y: rect.minY, width: min(wide, end - rect.minX), height: line), .body, color, bold: true)
            text(note, NSRect(x: rect.minX + wide, y: rect.minY + 2, width: max(end - rect.minX - wide, 0), height: line), .small, dim)
        } else {
            let beside: Type = row.color == "dim" && row.left == nil && !detail.isEmpty ? .small : .body  // a heading's
            let taken = detail.isEmpty ? 0 : 12 + size(detail, beside).width
            var start = rect.minX
            if let name = row.icon {
                let spot = NSRect(x: rect.minX, y: rect.minY, width: 18, height: 17)
                if !creature(name, NSPoint(x: spot.midX, y: spot.midY), 15, rgb(0x89dceb)) {
                    icon(name, spot, 13, color: row.color == nil ? rgb(0x89dceb) : color)
                }
                start += 28
            }
            text(row.text, NSRect(x: start, y: rect.minY, width: rect.maxX - start - taken, height: line), .body, color)
            text(detail, NSRect(x: rect.minX, y: rect.minY + (beside == .small ? 2 : 0), width: rect.width, height: line), beside,
                 row.color == nil ? dim : color, align: .right)
        }
        if let columns = row.columns, columns.count == 4 {  // each over its own column, as draw(Season) sets them
            let end = rect.maxX - 14, from = rect.minX + 212, to = end - 90, y = rect.minY + line - 1
            text(columns[0], NSRect(x: from - 60, y: y, width: 51, height: 15), .small, dim, align: .right)
            text(columns[1], NSRect(x: from, y: y, width: to - from, height: 15), .small, dim, align: .center)
            text(columns[2], NSRect(x: to + 9, y: y, width: 36, height: 15), .small, dim)
            text(columns[3], NSRect(x: end - 46, y: y, width: 46, height: 15), .small, plain, bold: true, align: .right)
        }
        if let chart = row.chart {
            draw(chart, NSRect(x: rect.minX, y: rect.minY, width: rect.width, height: rect.height - 8))
        }
        if let left = row.left {  // a meter: the part left, and a tick where an even spend would be
            let full = NSRect(x: rect.minX, y: rect.minY + 20, width: rect.width, height: 7)
            track.setFill()
            bar(full).fill()
            (row.color == nil ? colors["good"]! : color).setFill()
            var part = full
            part.size.width *= CGFloat(min(max(left, 0), 1))
            if part.width > 0 { part.size.width = max(part.width, part.height) }
            bar(part).fill()
            if row.blocked == true, part.width > 0 { hatch(part) }
            if let target = row.target {
                let tick = NSRect(x: full.minX + full.width * CGFloat(min(max(target, 0), 1)) - 1, y: full.minY - 2,
                                  width: 2, height: 11)
                plain.setFill()
                tick.fill()
                if part.width > 0 {  // dark where it crosses the fill: light on light does not show
                    NSGraphicsContext.saveGraphicsState()
                    bar(part).addClip()
                    rgb(0x1e1e2e).setFill()
                    tick.fill()
                    NSGraphicsContext.restoreGraphicsState()
                }
            }
        }
    }

    // An animal: its chance now on a line from the year's lowest to its highest, and in figures
    func draw(_ season: Season, _ row: Row, _ rect: NSRect) {
        let tint = rgb(0x89dceb), y = rect.minY
        if let name = row.icon {
            let spot = NSRect(x: rect.minX, y: y, width: 18, height: 17)
            if !creature(name, NSPoint(x: spot.midX, y: spot.midY), 14, tint) { icon(name, spot, 12, color: tint) }
        }
        text(row.text, NSRect(x: rect.minX + 26, y: y, width: 148, height: line), .body, plain)
        let end = rect.maxX - 14
        text(season.text, NSRect(x: end - 46, y: y, width: 46, height: line), .body, plain, bold: true, align: .right)
        if season.trend != 0 {
            icon(season.trend > 0 ? "arrow.up" : "arrow.down", NSRect(x: end + 3, y: y + 3, width: 11, height: 12), 8, color: dim)
        }
        let bar = NSRect(x: rect.minX + 212, y: y + 7, width: end - 90 - rect.minX - 212, height: 3)
        text(season.least, NSRect(x: bar.minX - 45, y: y + 2, width: 36, height: 15), .small, dim, align: .right)
        text(season.most, NSRect(x: bar.maxX + 9, y: y + 2, width: 36, height: 15), .small, dim)
        track.setFill()
        self.bar(bar).fill()
        let part = season.high > season.low ? min(max((season.now - season.low) / (season.high - season.low), 0), 1) : 0.5
        let mark = NSRect(x: bar.minX + bar.width * CGFloat(part) - 4.5, y: bar.midY - 4.5, width: 9, height: 9)
        (part >= 0.8 ? colors["good"]! : tint).setFill()  // near its best of the year
        NSBezierPath(ovalIn: mark).fill()
        if row.tall == true, let note = row.note {
            text(note, NSRect(x: rect.minX + 26, y: y + 18, width: rect.width - 26, height: 15), .small, dim)
        }
    }

    // of what stands over the rows: the title, or the picture that holds it
    func head(_ card: Card) -> CGFloat {
        if card.scene != nil { return min(max(bounds.height * 0.55, 424), 780) }
        return card.bare == true ? pad - 6 : pad + 24
    }

    func height(_ card: Card, _ width: CGFloat) -> CGFloat {
        card.rows.reduce(head(card) + pad) { $0 + height($1, width - pad * 2) }
    }

    // the card with the rows that fit in h, the last line counting the others; none when no row would be under its title
    func cut(_ card: Card, _ width: CGFloat, to h: CGFloat) -> Card? {
        if height(card, width) <= h { return card }
        var used = head(card) + pad + line
        let rows = Array(card.rows.prefix { used += height($0, width - pad * 2); return used <= h })
        if rows.isEmpty && card.scene == nil { return nil }  // a picture says something by itself
        var part = card
        part.rows = rows + [Row(text: "and \(card.rows.count - rows.count) more", color: "dim")]
        return part
    }

    // Where each card goes: each stays in its own column, so a card too high for it is cut.
    func arrange(_ cards: [Card]) -> [(Card, NSRect)] {
        var placed: [(Card, NSRect)] = []
        var cards = cards
        if bounds.height < 1000 {
            for i in cards.indices where cards[i].scene != nil { cards[i].rows.removeAll { $0.chart != nil } }
        }
        if bounds.height < 800 {  // the picture would push the warnings under it off the screen
            for i in cards.indices { cards[i].scene = nil }
        }
        let beside = bounds.width - scenic - narrow - gap * 4, three = beside >= 600  // else too narrow to read a list in
        let middle = min(wide, three ? beside : beside + narrow + gap)
        let start = three ? gap + (beside - middle) / 2 : gap, first = scenic
        var weather = cards.filter { $0.column == nil }
        let waiting = cards.filter { $0.column == 2 }
        let agents = cards.filter { $0.column == 3 }
        // the animals: as many as there is room for, and then what there is to say about them, from the top
        func over(_ cards: [Card]) -> Bool { cards.reduce(gap) { $0 + height($1, first) + gap } > bounds.height }
        for i in weather.indices {
            while over(weather), let last = weather[i].rows.lastIndex(where: { $0.spare == true }) { weather[i].rows.remove(at: last) }
            for j in weather[i].rows.indices where weather[i].rows[j].season != nil && weather[i].rows[j].note != nil {
                weather[i].rows[j].tall = true
                if over(weather) { weather[i].rows[j].tall = nil; break }
            }
        }
        var y = gap
        func stack(_ cards: [Card], _ x: CGFloat, _ width: CGFloat) {  // each may take what the later ones leave of an even share
            for (i, card) in cards.enumerated() {
                let room = bounds.height - y - gap, share = room / CGFloat(cards.count - i)
                let later = cards.dropFirst(i + 1).reduce(0) { $0 + min(height($1, width), share) + gap }
                guard let part = cut(card, width, to: min(height(card, width), room - later)),
                      height(part, width) <= room else { continue }  // never off the screen
                placed.append((part, NSRect(x: x, y: y, width: width, height: height(part, width))))
                y += height(part, width) + gap
            }
        }
        stack(weather, start, first)
        y = gap
        let x = start + first + gap
        if three {
            for card in waiting {  // the whole height, its notes on two lines where that has room for them
                var large = card
                let full = NSRect(x: x, y: gap, width: middle, height: bounds.height - gap * 2)
                for i in large.rows.indices where card.rows[i].name != nil {
                    large.rows[i].tall = true
                    if height(large, middle) > full.height { large.rows[i].tall = card.rows[i].tall }
                }
                if let fits = cut(large, middle, to: full.height) { placed.append((fits, full)) }
            }
            stack(agents, x + middle + gap, narrow)
        } else {
            stack(waiting + agents, x, middle)
        }
        return placed
    }

    func panel(_ rect: NSRect) {
        rgb(0x1e1e2e, 0.82).setFill()
        NSBezierPath(roundedRect: rect, xRadius: 12, yRadius: 12).fill()
    }

    override func draw(_ dirty: NSRect) {
        var cards = board.cards
        if let at = board.generated, Date().timeIntervalSince1970 - at > 300 {  // never old cards as current ones
            let format = DateFormatter()
            format.dateFormat = "EEE HH:mm"
            let since = at == 0 ? "nothing read yet" : "since \(format.string(from: Date(timeIntervalSince1970: at)))"
            cards.insert(Card(title: "Not updated", rows: [Row(text: "\(since): see the log", color: "bad")],
                              column: nil, scene: nil), at: 0)
        }
        for (card, rect) in arrange(cards) {
            panel(rect)
            let title = NSRect(x: rect.minX + pad, y: rect.minY + pad, width: rect.width - pad * 2, height: 20)
            if let scene = card.scene {
                draw(scene, NSRect(x: rect.minX, y: rect.minY, width: rect.width, height: head(card) - 10))
                label(card.title, title, .title, bold: true)
            } else if card.bare != true {
                text(card.title, title, .title, rgb(0x89b4fa), bold: true)
            }
            text(card.detail ?? "", title, .body, card.color.flatMap { colors[$0] } ?? dim, align: .right)
            var top = rect.minY + head(card)
            for row in card.rows {
                let high = height(row, rect.width - pad * 2)
                draw(row, NSRect(x: rect.minX + pad, y: top, width: rect.width - pad * 2, height: high))
                top += high
            }
        }
    }
}

// The beach.
extension BoardView {
    // Text on the picture, legible on any sky
    func label(_ s: String, _ rect: NSRect, _ type: Type, bold: Bool = false, align: NSTextAlignment = .left,
               mono: Bool = false) {
        NSGraphicsContext.saveGraphicsState()
        let shadow = NSShadow()
        shadow.shadowColor = rgb(0x11111b, 0.75)
        shadow.shadowBlurRadius = 3
        shadow.set()
        text(s, rect, type, rgb(0xeff1f5), bold: bold, align: align, mono: mono)
        NSGraphicsContext.restoreGraphicsState()
    }

    // An animal's outline in one color; false for a name that is none of ours
    @discardableResult
    func creature(_ name: String, _ center: NSPoint, _ size: CGFloat, _ color: NSColor) -> Bool {
        let glyphs = ["whale": "🐋", "dolphin": "🐬", "seal": "🦭", "shark": "🦈", "fish": "🐟", "jellyfish": "🪼",
                      "turtle": "🐢", "crab": "🦀", "shell": "🐚", "butterfly": "🦋"]
        if name == "bird" {
            gull(NSPoint(x: center.x + size * 0.1, y: center.y + size * 0.5), size * 1.1, all: color)
            return true
        }
        if name == "ray" {  // no letter has one: its wings, and a tail
            let wings = NSBezierPath(), r = size * 0.55, (x, y) = (center.x, center.y)
            wings.move(to: NSPoint(x: x, y: y - r * 0.7))
            for side in [1, -1] as [CGFloat] {
                let (from, to) = side > 0 ? (y - r * 0.7, y + r * 0.6) : (y + r * 0.6, y - r * 0.7)
                wings.curve(to: NSPoint(x: x + side * r * 1.2, y: y + r * 0.1), controlPoint1: NSPoint(x: x + side * r * 0.4, y: from),
                            controlPoint2: NSPoint(x: x + side * r * 0.9, y: y - r * 0.2))
                wings.curve(to: NSPoint(x: x, y: to), controlPoint1: NSPoint(x: x + side * r * 0.7, y: y),
                            controlPoint2: NSPoint(x: x + side * r * 0.3, y: to))
            }
            color.set()
            wings.fill()
            let tail = NSBezierPath()
            tail.move(to: NSPoint(x: x, y: y + r * 0.5))
            tail.line(to: NSPoint(x: x + r * 0.3, y: y + r * 1.4))
            tail.stroke()
            return true
        }
        guard let glyph = glyphs[name] as NSString? else { return false }
        let font: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: size)]
        let extent = glyph.size(withAttributes: font)
        let image = NSImage(size: extent, flipped: false) { rect in
            glyph.draw(at: .zero, withAttributes: font)
            color.setFill()
            rect.fill(using: .sourceIn)
            return true
        }
        image.draw(in: NSRect(x: center.x - extent.width / 2, y: center.y - extent.height / 2, width: extent.width,
                              height: extent.height), from: .zero, operation: .sourceOver, fraction: 1,
                   respectFlipped: true, hints: nil)
        return true
    }

    // A gull standing with its feet here, looking out to sea; in one color when it is an icon
    func gull(_ feet: NSPoint, _ size: CGFloat, all: NSColor? = nil, light: Double = 1) {
        func shade(_ night: UInt32, _ day: UInt32) -> NSColor { all ?? rgb(night).blended(withFraction: CGFloat(light), of: rgb(day))! }
        func shape(_ color: NSColor, _ points: [(CGFloat, CGFloat)]) {  // smooth, through the middles between the points
            let path = NSBezierPath(), at = points.map { NSPoint(x: feet.x + $0.0 * size, y: feet.y - $0.1 * size) }
            func middle(_ i: Int) -> NSPoint {
                let (a, b) = (at[i % at.count], at[(i + 1) % at.count])
                return NSPoint(x: (a.x + b.x) / 2, y: (a.y + b.y) / 2)
            }
            path.move(to: middle(0))
            for i in 1...at.count {
                let turn = at[i % at.count], from = path.currentPoint, to = middle(i)
                path.curve(to: to, controlPoint1: NSPoint(x: (from.x + turn.x * 2) / 3, y: (from.y + turn.y * 2) / 3),
                           controlPoint2: NSPoint(x: (to.x + turn.x * 2) / 3, y: (to.y + turn.y * 2) / 3))
            }
            color.setFill()
            path.fill()
        }
        for x in [-0.02, 0.09] as [CGFloat] {
            let leg = NSBezierPath()
            leg.move(to: NSPoint(x: feet.x + x * size, y: feet.y - size * 0.3))
            leg.line(to: NSPoint(x: feet.x + x * size, y: feet.y))
            leg.line(to: NSPoint(x: feet.x + (x + 0.09) * size, y: feet.y))
            leg.lineWidth = max(size * 0.045, 0.8)
            shade(0x9a6a5a, 0xe8894a).setStroke()
            leg.stroke()
        }
        shape(shade(0xa08a50, 0xf0b429), [(0.38, 0.93), (0.62, 0.86), (0.64, 0.78), (0.38, 0.80)])
        shape(shade(0x9aa0b8, 0xf7f8fb), [(0.16, 0.98), (0.40, 1.02), (0.48, 0.84), (0.36, 0.70), (0.38, 0.42), (0.10, 0.22),
                                          (-0.35, 0.30), (-0.72, 0.36), (-0.30, 0.56), (0.12, 0.70)])
        if all != nil { return }
        shape(shade(0x1a1b26, 0x2b2d3a), [(-0.42, 0.50), (-0.95, 0.30), (-0.88, 0.26), (-0.35, 0.33)])
        shape(shade(0x5d6480, 0x8f9bb3), [(0.22, 0.62), (0.20, 0.38), (-0.20, 0.30), (-0.62, 0.34), (-0.30, 0.56), (0.05, 0.68)])
        shade(0x11111b, 0x11111b).setFill()
        NSBezierPath(ovalIn: NSRect(x: feet.x + size * 0.32, y: feet.y - size * 0.91, width: size * 0.065, height: size * 0.065)).fill()
    }

    // The moon as it stands: the lit part of its disc, turned to face the sun
    func moon(_ moon: Body, _ center: NSPoint, _ r: CGFloat, _ alpha: CGFloat) {
        NSGraphicsContext.saveGraphicsState()
        let turn = NSAffineTransform()
        turn.translateX(by: center.x, yBy: center.y)
        turn.rotate(byDegrees: CGFloat(moon.limb ?? 90) - 90)  // drawn lit on the right; the view is flipped: clockwise
        turn.concat()
        rgb(0x6c7086, 0.45 * alpha).setFill()
        NSBezierPath(ovalIn: NSRect(x: -r, y: -r, width: r * 2, height: r * 2)).fill()
        let edge = NSBezierPath(), inner = r * CGFloat(1 - 2 * (moon.lit ?? 1))  // where the shadow's edge crosses the middle
        for i in 0...60 {
            let a = CGFloat(i) / 60 * .pi - .pi / 2
            let p = NSPoint(x: r * cos(a), y: r * sin(a))
            i == 0 ? edge.move(to: p) : edge.line(to: p)
        }
        for i in 0...60 {
            let a = .pi / 2 - CGFloat(i) / 60 * .pi
            edge.line(to: NSPoint(x: inner * cos(a), y: r * sin(a)))
        }
        edge.close()
        rgb(0xf5e9cf, alpha).setFill()
        edge.fill()
        rgb(0xf5e9cf, 0.4 * alpha).setStroke()  // a new moon's too
        NSBezierPath(ovalIn: NSRect(x: -r, y: -r, width: r * 2, height: r * 2)).stroke()
        NSGraphicsContext.restoreGraphicsState()
    }

    // The view out to sea from the beach: every bearing from the left hand to the right at its place on the horizon, with the
    // sun and the moon where they are. Under it the same water cut open from the side, where it is measured.
    func draw(_ scene: Scene, _ rect: NSRect) {
        let w = rect.width, x0 = rect.minX, y0 = rect.minY
        let k = min(max(w / 420, 1), 1.6)  // what is drawn grows with the picture; the words do not
        func mix(_ a: UInt32, _ b: UInt32, _ part: Double) -> NSColor {
            rgb(a).blended(withFraction: CGFloat(min(max(part, 0), 1)), of: rgb(b))!
        }
        func ease(_ v: Double) -> Double { let t = min(max(v, 0), 1); return t * t * (3 - 2 * t) }
        // repeatable scatter for stars and rain, so that nothing jumps between two drawings
        func scatter(_ i: Int, _ salt: Int) -> CGFloat {
            let v = sin(Double(i * 127 + salt * 311)) * 43758.5453
            return CGFloat(v - v.rounded(.down))
        }
        var taken: [NSRect] = []  // where text stands: the sun's and the moon's looks for room beside it
        func note(_ s: String, _ at: NSPoint, right: Bool = false) {  // a measurement, from here or up to here
            let wide = CGFloat(s.count) * 6.8, box = NSRect(x: right ? at.x - wide : at.x, y: at.y, width: wide, height: 15)
            label(s, box.insetBy(dx: -1, dy: 0), .small, align: right ? .right : .left, mono: true)
            taken.append(box)
        }
        func bold(_ s: String, _ at: NSPoint, _ type: Type) {
            let extent = self.size(s, type), box = NSRect(x: at.x, y: at.y, width: extent.width * 1.1 + 2, height: extent.height)
            label(s, box, type, bold: true)
            taken.append(box)
        }
        func stroke(_ points: [NSPoint], _ color: NSColor, _ width: CGFloat = 1, dash: [CGFloat] = []) {
            guard let first = points.first else { return }
            let path = NSBezierPath()
            path.move(to: first)
            points.dropFirst().forEach { path.line(to: $0) }
            path.lineWidth = width
            path.lineCapStyle = .round
            if !dash.isEmpty { path.setLineDash(dash, count: dash.count, phase: 0) }
            color.setStroke()
            path.stroke()
        }
        func faded(_ alpha: CGFloat, _ draw: () -> Void) {
            NSGraphicsContext.saveGraphicsState()
            NSGraphicsContext.current!.cgContext.setAlpha(alpha)
            draw()
            NSGraphicsContext.restoreGraphicsState()
        }
        let up = scene.sun?.up ?? 20, cloud = min(max(scene.air?.cloud ?? 0, 0), 1)
        let light = ease((up + 10) / 18), dark = ease((-up - 4) / 8)
        let life = scene.life ?? [], kind = scene.air?.kind ?? "", speed = scene.wind?.speed ?? 0
        // where the wind blows, as seen: to the right (1) or the left (-1), and out to sea (1) or in from it (-1)
        let toward = scene.wind?.toward.map { CGFloat($0) * .pi / 180 }
        let across = toward.map { sin($0) } ?? 0

        // from top to bottom: the sky, the horizon, the sea, the sand, and the cut through them
        let more = max(rect.height - 424, 0)
        let horizon = y0 + 162 + more * 0.32, cut = horizon + 102 + more * 0.36
        let paper = NSRect(x: x0, y: cut, width: w, height: rect.maxY - cut)

        NSGraphicsContext.saveGraphicsState()
        NSBezierPath(roundedRect: NSRect(x: x0, y: y0, width: w, height: rect.height + 12), xRadius: 12, yRadius: 12).addClip()
        NSBezierPath(rect: rect).addClip()
        NSGraphicsContext.saveGraphicsState()
        NSBezierPath(rect: NSRect(x: x0, y: y0, width: w, height: cut - y0)).addClip()

        func written(_ x: CGFloat, _ y: CGFloat) -> Bool { y < 54 && (x < w * 0.5 || x > w * 0.76) }  // no stars or rain there

        // sky: by the sun's height, greyed by the clouds
        func sky(_ night: UInt32, _ dusk: UInt32, _ day: UInt32, _ grey: UInt32, _ greyNight: UInt32) -> NSColor {
            let clear = up < -3 ? mix(night, dusk, (up + 15) / 12) : mix(dusk, day, (up + 3) / 13)
            return clear.blended(withFraction: CGFloat(cloud * 0.8), of: mix(greyNight, grey, light))!
        }
        let zenith = scene.sun == nil ? rgb(0x363a4f) : sky(0x0f1020, 0x2b3566, 0x2d68a6, 0x586a80, 0x181926)
        let low = scene.sun == nil ? rgb(0x5b6078) : sky(0x24305a, 0xe08e79, 0x97c6df, 0x98a5b1, 0x2f3347)
        NSGradient(starting: zenith, ending: low)!.draw(in: NSRect(x: x0, y: y0, width: w, height: horizon - y0), angle: 90)
        if scene.sun != nil, dark > 0 {
            for i in 0..<Int(60 * k * k) where !written(scatter(i, 1) * w, scatter(i, 2) * (horizon - y0)) {
                let r = 0.5 + scatter(i, 3) * 0.7
                rgb(0xf5f5ff, CGFloat(dark * (1 - cloud)) * (0.35 + scatter(i, 4) * 0.6)).setFill()
                NSBezierPath(ovalIn: NSRect(x: x0 + scatter(i, 1) * w, y: y0 + scatter(i, 2) * (horizon - y0), width: r * 2,
                                            height: r * 2)).fill()
            }
        }
        for i in 0..<Int((cloud * 9).rounded()) {  // thin ones, high up
            let x = x0 + w * scatter(i, 21), y = y0 + (horizon - y0) * (0.22 + 0.6 * scatter(i, 22)), long = (50 + 90 * scatter(i, 23)) * k
            NSGradient(colors: [rgb(0xffffff, 0), rgb(0xffffff, 0.05 + 0.13 * CGFloat(light)), rgb(0xffffff, 0)])!
                .draw(in: NSBezierPath(ovalIn: NSRect(x: x - long / 2, y: y, width: long, height: 3 + 3 * scatter(i, 24))), angle: 0)
        }
        // clouds: as many as cover the sky
        let spots: [(CGFloat, CGFloat, CGFloat)] = [(0.66, 0.42, 1.2), (0.2, 0.55, 0.95), (0.42, 0.68, 0.85), (0.88, 0.62, 1.05),
                                                    (0.06, 0.78, 0.9), (0.6, 0.82, 0.75)]
        for (x, y, small) in spots.prefix(Int((cloud * 6).rounded())) {
            let size = small * k
            let puff = NSBezierPath(), at = NSPoint(x: x0 + w * x, y: y0 + (horizon - y0) * y)
            puff.windingRule = .nonZero
            for (dx, dy, r) in [(-20, 0, 9), (-8, -7, 13), (8, -4, 11), (20, 1, 8)] as [(CGFloat, CGFloat, CGFloat)] {
                puff.appendOval(in: NSRect(x: at.x + (dx - r) * size, y: at.y + (dy - r) * size, width: r * 2 * size, height: r * 2 * size))
            }
            puff.appendRoundedRect(NSRect(x: at.x - 29 * size, y: at.y, width: 57 * size, height: 9 * size), xRadius: 4.5 * size, yRadius: 4.5 * size)
            let stormy = kind == "storm" || scene.air?.heavy == true
            let lit = mix(stormy ? 0x3a3c50 : 0x52566e, stormy ? 0x647084 : 0xf4f6fa, light)
            let under = mix(stormy ? 0x252638 : 0x353949, stormy ? 0x3c4658 : 0xaebdca, light)
            let thick = 0.6 + 0.2 * CGFloat(dark)
            NSGradient(starting: lit.withAlphaComponent(thick), ending: under.withAlphaComponent(thick * 0.8))!.draw(in: puff, angle: 90)
        }
        if kind == "storm" { icon("bolt.fill", NSRect(x: x0 + w * 0.58, y: horizon - 62, width: 30, height: 40), 26) }

        // the sea, up to a waterline that comes nearer as the tide rises
        let yearly = scene.tide.map { max($0.high - $0.low, 1) } ?? 1
        func reach(_ feet: Double) -> CGFloat {
            horizon + 50 + more * 0.1 + (22 + more * 0.05) * CGFloat(min(max((feet - (scene.tide?.low ?? 0)) / yearly, 0), 1))
        }
        let water = scene.tide.map { reach($0.height) } ?? horizon + 62 + more * 0.12
        func shore(_ y: CGFloat) -> [NSPoint] {
            stride(from: x0 - 2, through: x0 + w + 4, by: 4).map { x in
                let a = (x - x0) / w * 2 * .pi
                return NSPoint(x: x, y: y + 2.4 * sin(a * 1.4 + 0.6) + 1.1 * sin(a * 3.7))
            }
        }
        func fill(under line: [NSPoint], to bottom: CGFloat, _ from: NSColor, _ to: NSColor) {
            let path = NSBezierPath()
            path.move(to: NSPoint(x: x0 - 2, y: bottom))
            line.forEach { path.line(to: $0) }
            path.line(to: NSPoint(x: x0 + w + 4, y: bottom))
            path.close()
            NSGradient(starting: from, ending: to)!.draw(in: path, angle: 90)
        }
        let grey = CGFloat(cloud * 0.35)
        let far = mix(0x1c2f57, 0x3f86b4, light).blended(withFraction: grey, of: mix(0x262b40, 0x6d8494, light))!
        let near = mix(0x2b4a70, 0x74c3c9, light).blended(withFraction: grey, of: mix(0x33384d, 0x8fa5a9, light))!
        NSGradient(starting: far, ending: near)!.draw(in: NSRect(x: x0, y: horizon, width: w, height: water + 6 - horizon), angle: 90)
        stroke([NSPoint(x: x0, y: horizon), NSPoint(x: x0 + w, y: horizon)], rgb(0xeff1f5, 0.35))
        let foam = rgb(0xffffff, 0.35 + 0.45 * CGFloat(light))
        let swell = CGFloat(min(max(scene.waves?.height ?? 1, 0.3), 8))
        for i in 1..<16 {  // the swell, closer together the farther out; whitecaps from a fresh breeze on
            let part = pow(CGFloat(i) / 16, 1.7), y = horizon + (water - horizon) * part
            let long = (26 + 120 * part) * k, rise = (0.5 + swell * 0.45) * part * k * 1.6
            var x = x0 - long * scatter(i, 8)
            var j = 0
            while x < x0 + w {
                let wide = long * (0.6 + 0.7 * scatter(i * 31 + j, 9))
                let ridge = NSBezierPath()
                ridge.move(to: NSPoint(x: x, y: y))
                ridge.curve(to: NSPoint(x: x + wide, y: y), controlPoint1: NSPoint(x: x + wide * 0.35, y: y - rise),
                            controlPoint2: NSPoint(x: x + wide * 0.65, y: y - rise))
                let trough = ridge.copy() as! NSBezierPath
                trough.close()
                rgb(0x0f2742, 0.10 + 0.14 * part).setFill()
                trough.fill()
                let white = speed >= 13 && (i + j) % 4 == 0
                ridge.lineWidth = white ? 1.8 : 0.6 + part
                ridge.lineCapStyle = .round
                (white ? foam : rgb(0xeff1f5, 0.12 + 0.16 * part)).setStroke()
                ridge.stroke()
                x += wide + long * (0.3 + 0.8 * scatter(i * 17 + j, 10))
                j += 1
            }
        }
        let height = CGFloat(min(max(scene.waves?.height ?? 0, 0), 9))
        for i in 0..<(scene.waves == nil ? 0 : min(1 + Int(height), 4)) {  // breakers: more and higher ones in a higher sea
            let y = water - (9 + CGFloat(i) * 10) * k, thick = min(1.2 + height * 0.45, 4.5) * (1 - CGFloat(i) * 0.18) * k
            if y - thick * 3 < horizon + 16 { continue }  // no surf in the sky where the sea is narrow
            let line = shore(y)
            for part in 0..<3 {  // a dark face under a curling white lip, and its foam breaking up
                let from = Int(CGFloat(line.count) * (CGFloat(part) + scatter(i * 3 + part, 10) * 0.45) / 3)
                let to = min(from + Int(CGFloat(line.count) * (0.16 + 0.12 * scatter(i * 3 + part, 11))), line.count)
                if from >= to - 2 { continue }
                let lip = line[from..<to].enumerated().map { n, p in
                    NSPoint(x: p.x, y: p.y - thick * 1.3 * sin(CGFloat(n) / CGFloat(to - from - 1) * .pi))
                }
                let face = NSBezierPath()
                face.move(to: lip[0])
                lip.dropFirst().forEach { face.line(to: $0) }
                line[from..<to].reversed().forEach { face.line(to: NSPoint(x: $0.x, y: $0.y + thick * 0.9)) }
                face.close()
                NSGradient(starting: rgb(0x8fdccf, 0.25 + 0.35 * CGFloat(light)), ending: rgb(0x10304f, 0.35))!.draw(in: face, angle: 90)
                stroke(lip, foam, thick)
                for n in 0..<Int(10 + height * 5) {
                    let p = lip[min(Int(scatter(i * 41 + part * 7 + n, 25) * CGFloat(lip.count)), lip.count - 1)]
                    let r = (0.6 + scatter(n, 26) * 1.2) * (1 - CGFloat(i) * 0.15)
                    foam.setFill()
                    NSBezierPath(ovalIn: NSRect(x: p.x - r, y: p.y - r + (scatter(n, 27) - 0.65) * thick * 3, width: r * 2, height: r * 2)).fill()
                }
            }
        }

        // the sun and the moon: x is the true bearing, y the true altitude
        let rise = (horizon - y0 - 66) / 80  // the highest is still under the words at the top
        func place(_ bearing: Double, _ altitude: Double) -> NSPoint {
            NSPoint(x: x0 + w * CGFloat(0.5 + bearing / 180), y: horizon - CGFloat(altitude) * rise)
        }
        func path(_ body: Body, _ color: NSColor) {
            for run in body.past ?? [] { stroke(run.filter { $0.count > 1 }.map { place($0[0], $0[1]) }, color.withAlphaComponent(0.22)) }
            let left = color.withAlphaComponent(body.below ? 0.35 : 0.7)
            for run in body.ahead ?? [] { stroke(run.filter { $0.count > 1 }.map { place($0[0], $0[1]) }, left, 1.3, dash: [0.5, 4.5]) }
        }
        func sun(_ p: NSPoint) {
            let color = mix(0xffb27a, 0xffe9a8, up / 18), bright = CGFloat(1 - cloud * 0.4)
            NSGradient(starting: color.withAlphaComponent(0.5 * bright), ending: color.withAlphaComponent(0))!
                .draw(fromCenter: p, radius: 0, toCenter: p, radius: 38 * k, options: [])
            color.withAlphaComponent(bright).setFill()
            NSBezierPath(ovalIn: NSRect(x: p.x - 9 * k, y: p.y - 9 * k, width: 18 * k, height: 18 * k)).fill()
        }
        let warm = rgb(0xffe0a0), pale = rgb(0xdfe3f5)
        let bodies = [(scene.sun, warm, false), (scene.moon, pale, true)].compactMap { b in b.0.map { ($0, b.1, b.2) } }
        NSGraphicsContext.saveGraphicsState()
        NSBezierPath(rect: NSRect(x: x0, y: y0, width: w, height: horizon - y0)).addClip()
        bodies.forEach { path($0.0, $0.1) }
        var marks: [(String, NSPoint, CGFloat)] = []  // each with what it says and how much room it takes
        for (body, color, isMoon) in bodies {
            if body.below { continue }
            let behind = abs(body.bearing) > 90, side: CGFloat = body.bearing < 0 ? -1 : 1
            var p = place(body.bearing, body.up)
            p.x = min(max(p.x, x0 + 14), x0 + w - 14)
            p.y = min(max(p.y, y0 + 60), horizon)
            if behind {  // at the edge it is nearest to, dimmed, and said to be behind
                p.x -= side * 8
                if let other = marks.first, hypot(other.1.x - p.x, other.1.y - p.y) < 26 { p.x -= side * 28 }
            }
            faded(behind ? 0.45 : 1) {
                if isMoon { moon(body, p, 9 * k, 1) } else { sun(p) }
                if behind {
                    let tip = p.x + side * 17
                    stroke([NSPoint(x: tip - side * 4, y: p.y - 5), NSPoint(x: tip, y: p.y), NSPoint(x: tip - side * 4, y: p.y + 5)], color, 1.6)
                }
            }
            marks.append(((body.text ?? "") + (behind ? ", behind you" : ""), p, 12 * k))
            if !behind, cloud < 0.75, body.up < 55 {  // its light on the water
                NSGraphicsContext.saveGraphicsState()
                NSGraphicsContext.current!.cgContext.resetClip()
                NSBezierPath(rect: NSRect(x: x0, y: horizon, width: w, height: water - horizon)).addClip()
                for i in 0..<14 {
                    let y = horizon + 2 + (water - horizon) * CGFloat(i) / 14, long = (3 + CGFloat(i) * 0.9) * (0.6 + scatter(i, 13))
                    let x = p.x + (scatter(i, 14) - 0.5) * (4 + CGFloat(i))
                    stroke([NSPoint(x: x - long, y: y), NSPoint(x: x + long, y: y)], color.withAlphaComponent((isMoon ? 0.3 : 0.5) * CGFloat(1 - cloud)), 1.4)
                }
                NSGraphicsContext.restoreGraphicsState()
            }
        }
        NSGraphicsContext.restoreGraphicsState()
        for (body, color, _) in bodies where body.below {  // under the horizon there is only where it will come up
            guard let bearing = body.rise else { continue }
            let behind = abs(bearing) > 90, side: CGFloat = bearing < 0 ? -1 : 1
            var p = place(bearing, 0)
            p.x = min(max(p.x, x0 + 12), x0 + w - 12)
            if let other = marks.first(where: { hypot($0.1.x - p.x, $0.1.y - p.y) < 14 }) { p.x = other.1.x - side * 16 }
            faded(behind ? 0.5 : 1) {
                color.setStroke()
                let ring = NSBezierPath(ovalIn: NSRect(x: p.x - 4, y: p.y - 4, width: 8, height: 8))
                ring.lineWidth = 1.5
                ring.stroke()
            }
            marks.append(((body.text ?? "") + (behind ? ", behind you" : ""), p, 6))
        }
        if let faces = scene.faces {  // which way it is, under the horizon
            for (i, name) in ["N", "NE", "E", "SE", "S", "SW", "W", "NW"].enumerated() {
                let bearing = (Double(i) * 45 - faces + 540).truncatingRemainder(dividingBy: 360) - 180
                guard abs(bearing) <= 86 else { continue }
                let x = place(bearing, 0).x, box = NSRect(x: x - 12, y: horizon + 4, width: 24, height: 14)
                stroke([NSPoint(x: x, y: horizon - 2), NSPoint(x: x, y: horizon + 3)], rgb(0xeff1f5, 0.7))
                label(name, box, .small, align: .center, mono: true)
                taken.append(box)
            }
        }

        for (i, name) in life.filter({ ["whale", "dolphin", "seal", "shark", "ray", "turtle"].contains($0) }).prefix(2).enumerated() {
            // breaking the surface: what is under it is cut away
            let at = NSPoint(x: x0 + w * (i == 0 ? 0.64 : 0.85), y: horizon + (water - horizon) * (i == 0 ? 0.55 : 0.34))
            let size = (i == 0 ? 24 : 17) * k
            for n in 0..<(name == "dolphin" && i == 0 ? 3 : 1) {  // dolphins come in company
                let p = NSPoint(x: at.x + CGFloat(n) * size * 0.95, y: at.y + CGFloat(n % 2) * 5 * k), s = size * (1 - CGFloat(n) * 0.18)
                NSGraphicsContext.saveGraphicsState()
                NSBezierPath(rect: NSRect(x: p.x - s, y: p.y - s * 1.3, width: s * 2, height: s * 1.5)).addClip()
                creature(name, p, s, mix(0x8494b8, 0x1f3a56, light))
                NSGraphicsContext.restoreGraphicsState()
                stroke([NSPoint(x: p.x - s * 0.6, y: p.y + s * 0.2), NSPoint(x: p.x + s * 0.6, y: p.y + s * 0.2)], foam, 1.4)
                stroke([NSPoint(x: p.x - s * 0.9, y: p.y + s * 0.36), NSPoint(x: p.x - s * 0.3, y: p.y + s * 0.36)], rgb(0xffffff, 0.25), 1)
                for d in 0..<7 {
                    foam.setFill()
                    NSBezierPath(ovalIn: NSRect(x: p.x + (scatter(d + n * 9, 28) - 0.5) * s * 1.4, y: p.y + s * 0.2 - scatter(d + n * 9, 29) * s * 0.3,
                                                width: 1.6, height: 1.6)).fill()
                }
            }
        }
        if life.contains("bird") {  // a line of pelicans gliding low over the swell
            let ink = mix(0x171a28, 0x3a3f52, light).withAlphaComponent(0.85)
            for n in 0..<5 {
                let p = NSPoint(x: x0 + w * 0.36 + CGFloat(n) * 25 * k, y: horizon - (17 - CGFloat(n) * 3.2) * k)
                let span = (11 - CGFloat(n) * 0.9) * k, lift = span * (0.2 + 0.35 * scatter(n, 30))
                let bird = NSBezierPath()
                bird.move(to: NSPoint(x: p.x - span, y: p.y - lift * 0.2))
                bird.curve(to: p, controlPoint1: NSPoint(x: p.x - span * 0.6, y: p.y - lift), controlPoint2: NSPoint(x: p.x - span * 0.25, y: p.y - lift * 0.8))
                bird.curve(to: NSPoint(x: p.x + span, y: p.y - lift * 0.2), controlPoint1: NSPoint(x: p.x + span * 0.25, y: p.y - lift * 0.8),
                           controlPoint2: NSPoint(x: p.x + span * 0.6, y: p.y - lift))
                bird.lineWidth = 1.5 * k
                bird.lineCapStyle = .round
                ink.setStroke()
                bird.stroke()
                ink.setFill()
                NSBezierPath(ovalIn: NSRect(x: p.x - span * 0.3, y: p.y - span * 0.18, width: span * 0.6, height: span * 0.36)).fill()
                let bill = NSBezierPath()
                bill.move(to: NSPoint(x: p.x - span * 0.2, y: p.y - span * 0.22))
                bill.line(to: NSPoint(x: p.x - span * 0.78, y: p.y + span * 0.16))
                bill.line(to: NSPoint(x: p.x - span * 0.2, y: p.y + span * 0.12))
                bill.close()
                bill.fill()
            }
        }

        // the sand, dark as far as the last high tide came while the water goes out; dashed how far it has yet to come
        let dry = mix(0x5d5566, 0xdcc49c, light).blended(withFraction: CGFloat(cloud * 0.2), of: mix(0x4a4658, 0xa89f94, light))!
        fill(under: shore(water), to: cut + 1, dry, dry.blended(withFraction: 0.18, of: rgb(0x2c2a3c))!)
        if let tide = scene.tide {
            let line = reach(tide.to)
            if tide.rising {
                stroke(shore(line), rgb(0xeff1f5, 0.75), 1, dash: [3, 4])
            } else {
                let wet = NSBezierPath()
                shore(water).enumerated().forEach { $0.offset == 0 ? wet.move(to: $0.element) : wet.line(to: $0.element) }
                shore(max(line, water)).reversed().forEach { wet.line(to: $0) }
                wet.close()
                mix(0x3d3848, 0x9c8264, light).withAlphaComponent(0.75).setFill()
                wet.fill()
            }
        }
        stroke(shore(water), rgb(0xffffff, 0.5 + 0.4 * CGFloat(light)), 2)
        let beach = cut - water
        if beach > 8 {
            NSGradient(starting: near.withAlphaComponent(0.45), ending: near.withAlphaComponent(0))!
                .draw(in: NSRect(x: x0, y: water + 3, width: w, height: min(beach * 0.3, 14 * k)), angle: 90)
            let lace = shore(water)
            for i in 0..<Int(110 * k) {  // the foam the last wave left
                let p = lace[min(Int(scatter(i, 31) * CGFloat(lace.count)), lace.count - 1)], r = 0.5 + scatter(i, 32) * 1.5
                rgb(0xffffff, (0.2 + 0.5 * CGFloat(light)) * scatter(i, 33)).setFill()
                NSBezierPath(ovalIn: NSRect(x: p.x, y: p.y + scatter(i, 34) * 6 * k - 2, width: r * 2, height: r * 1.3)).fill()
            }
            for i in 0..<Int(240 * k) {  // grit and broken shell
                let y = water + 8 + scatter(i, 35) * (beach - 8), r = 0.4 + scatter(i, 36) * 0.8
                (i % 5 == 0 ? rgb(0xfff4e0, 0.15 + 0.35 * CGFloat(light)) : rgb(0x3b3040, 0.28)).setFill()
                NSBezierPath(ovalIn: NSRect(x: x0 + scatter(i, 37) * w, y: y, width: r * 2, height: r * 1.5)).fill()
            }
            for line in [0.52, 0.74] as [CGFloat] {  // ripples the water left in the sand
                let at = water + beach * line
                for i in 0..<7 {
                    let x = x0 + w * (CGFloat(i) + scatter(i, Int(line * 100))) / 7, long = (14 + 30 * scatter(i, 38)) * k
                    stroke([NSPoint(x: x, y: at), NSPoint(x: x + long * 0.5, y: at - 1.5), NSPoint(x: x + long, y: at)], rgb(0x3b3040, 0.22), 1)
                }
            }
            for i in 0..<Int(46 * k) {  // weed and shell along the high water's line
                let x = x0 + scatter(i, 39) * w, y = water + beach * 0.4 + 2.5 * sin(x / 37) + scatter(i, 40) * 3
                stroke([NSPoint(x: x, y: y), NSPoint(x: x + 2 + scatter(i, 41) * 4, y: y + (scatter(i, 42) - 0.5) * 3)],
                       mix(0x33303a, 0x6d5a3e, light).withAlphaComponent(0.8), 1.3)
            }
        }

        // the dune's grass and the windsock follow the wind
        let ground = cut - 9, bend = CGFloat(min(speed / 30, 1)) * across
        for (from, wide, high, blades) in [(x0, w * 0.27, 24 * k, 34), (x0 + w * 0.82, w * 0.18, 13 * k, 16)] {
            let dune = NSBezierPath()
            let left = from == x0
            dune.move(to: NSPoint(x: from, y: cut + 1))
            dune.line(to: NSPoint(x: from, y: left ? cut - high : cut + 1))
            dune.curve(to: NSPoint(x: from + wide, y: left ? cut + 1 : cut - high),
                       controlPoint1: NSPoint(x: from + wide * 0.45, y: left ? cut - high * 1.15 : cut - 2),
                       controlPoint2: NSPoint(x: from + wide * 0.65, y: left ? cut - 2 : cut - high * 1.15))
            dune.line(to: NSPoint(x: from + wide, y: cut + 1))
            dune.close()
            NSGradient(starting: mix(0x6a6070, 0xead7ae, light), ending: mix(0x4c4557, 0xc4a87e, light))!.draw(in: dune, angle: 90)
            for i in 0..<blades {
                let part = scatter(i, left ? 43 : 44), x = from + wide * (left ? part * 0.7 : 0.35 + part * 0.65)
                let foot = cut - high * (left ? 1 - part : part) * 0.7 + 2, tall = (10 + scatter(i, 11) * 24) * k
                let tip = NSPoint(x: x + (scatter(i, 12) - 0.5) * 12 + bend * 22 * k, y: foot - tall * (1 - abs(bend) * 0.35))
                let blade = NSBezierPath()
                blade.move(to: NSPoint(x: x, y: foot))
                blade.curve(to: tip, controlPoint1: NSPoint(x: x, y: foot - tall * 0.5), controlPoint2: NSPoint(x: (x + tip.x) / 2, y: tip.y))
                blade.lineWidth = 1.2
                mix(0x4f665e, i % 3 == 0 ? 0x8d9a55 : 0x5f7f47, light).setStroke()
                blade.stroke()
                if i % 6 == 0 {  // a sea oat's head, nodding
                    for n in 0..<5 {
                        mix(0x8a7a5a, 0xd9b36a, light).setFill()
                        NSBezierPath(ovalIn: NSRect(x: tip.x + CGFloat(n) * (1.2 + bend * 2) - 1.5, y: tip.y + CGFloat(n) * 2.6 - 3,
                                                    width: 3, height: 4.5)).fill()
                    }
                }
            }
        }
        if life.contains("bird"), beach > 8 {  // sanderlings running the water's edge
            for n in 0..<4 {
                let feet = NSPoint(x: x0 + w * 0.47 + CGFloat(n) * 19 * k + scatter(n, 45) * 8, y: water + 9 * k + scatter(n, 46) * 6)
                gull(feet, (8 + scatter(n, 47) * 2) * k, light: light)
            }
        }
        if let wind = scene.wind {
            var beside = x0 + 50
            if let toward, let title = wind.title {
                windFrom(NSPoint(x: x0 + pad, y: y0 + 56), toward, wind.side ?? "", wind.behind ?? "")
                label(title, NSRect(x: x0 + pad + 54, y: y0 + 63, width: 200, height: line), .body, bold: true)
                label(wind.text, NSRect(x: x0 + pad + 54, y: y0 + 83, width: 220, height: 16), .small)
                if wind.side == "behind" {  // what brings the bugs, marked in its color
                    colors["warn"]!.setFill()
                    let wide = size(title, .body).width * 1.06
                    NSRect(x: x0 + pad + 54, y: y0 + 81, width: min(wide, 200), height: 2).fill()
                }
                taken.append(NSRect(x: x0 + pad, y: y0 + 54, width: 270, height: 56))
            }
            if let toward {
                let pole = NSPoint(x: x0 + w * 0.2, y: ground - 24 * k), top = NSPoint(x: pole.x, y: pole.y - 48 * k)
                stroke([pole, NSPoint(x: top.x, y: top.y - 11)], rgb(0xeff1f5, 0.95), 2)
                NSGraphicsContext.saveGraphicsState()
                let grow = NSAffineTransform()
                grow.translateX(by: top.x, yBy: top.y)
                grow.scale(by: k)
                grow.translateX(by: -top.x, yBy: -top.y)
                grow.concat()
                windsock(top, toward, CGFloat(speed), top.y + 48)
                NSGraphicsContext.restoreGraphicsState()
                taken.append(NSRect(x: top.x - 24 * k, y: top.y - 30 * k, width: 48 * k, height: 60 * k))
                beside = pole.x + 16
            }
            if wind.title == nil { note(wind.text, NSPoint(x: beside, y: ground - 10)) }
        }
        for (i, name) in life.filter({ ["crab", "shell"].contains($0) }).prefix(2).enumerated() {
            creature(name, NSPoint(x: x0 + w * (i == 0 ? 0.72 : 0.8), y: ground - 1), 14 * k, mix(0xb4a6b0, 0x5f4c42, light))
        }
        if life.contains("butterfly") { creature("butterfly", NSPoint(x: x0 + 26, y: cut - 40), 13, mix(0x8a6a5a, 0xfab387, light)) }
        gull(NSPoint(x: x0 + w * 0.92, y: ground + 3), 27 * k, light: light)

        if kind == "rain" || kind == "storm" || kind == "snow" {
            for i in 0..<(scene.air?.heavy == true ? 120 : 55) {
                let p = NSPoint(x: x0 + scatter(i, 5) * w, y: y0 + scatter(i, 6) * (cut - y0 - 34))
                if written(p.x - x0, p.y - y0) { continue }
                if kind == "snow" {
                    rgb(0xffffff, 0.8).setFill()
                    NSBezierPath(ovalIn: NSRect(x: p.x, y: p.y, width: 2.6, height: 2.6)).fill()
                } else {
                    stroke([p, NSPoint(x: p.x + across * CGFloat(min(speed, 40)) * 0.35, y: p.y + 10)], rgb(0xbfe3f5, 0.5))
                }
            }
        }
        if kind == "fog" {
            let clear = mix(0x9399b2, 0xe6ebf0, light).withAlphaComponent(0), thick = clear.withAlphaComponent(0.6)
            for y in [-70, -28, 14] as [CGFloat] {
                NSGradient(colors: [clear, thick, clear])!.draw(in: NSRect(x: x0, y: horizon + y, width: w, height: 84), angle: 90)
            }
        }
        NSGraphicsContext.restoreGraphicsState()

        if let air = scene.air {
            label(air.text, NSRect(x: x0 + w - pad - 110, y: y0 + 8, width: 110, height: 42), .headline, align: .right)
            label(air.detail, NSRect(x: x0 + pad, y: y0 + 34, width: w * 0.6, height: 16), .small)
            taken.append(NSRect(x: x0 + pad, y: y0 + 34, width: self.size(air.detail, .small).width, height: 16))
            taken.append(NSRect(x: x0 + w - pad - 82, y: y0 + 8, width: 82, height: 42))
        }
        taken.append(NSRect(x: x0 + pad, y: y0 + 12, width: 170, height: 20))  // the card's title
        measure(scene, paper, { note($0, $1, right: $2) }, bold, { stroke($0, $1, $2, dash: $3) })

        // last, where there is room left: how long until the sun and the moon rise or set
        taken += marks.map { NSRect(x: $0.1.x - $0.2, y: $0.1.y - $0.2, width: $0.2 * 2, height: $0.2 * 2) }
        for (text, p, r) in marks where !text.isEmpty {
            let wide = CGFloat(text.count) * 6.8, x = min(max(p.x - wide / 2, x0 + 8), x0 + w - 8 - wide)
            let places = [NSPoint(x: x, y: p.y - r - 17), NSPoint(x: x, y: p.y + r + 3), NSPoint(x: p.x + r + 5, y: p.y - 7),
                          NSPoint(x: p.x - r - 5 - wide, y: p.y - 7), NSPoint(x: x, y: p.y - r - 33),
                          NSPoint(x: x, y: p.y + r + 19), NSPoint(x: x, y: p.y - r - 49), NSPoint(x: x, y: p.y - r - 64)]
            func free(_ at: NSPoint) -> Bool {
                let box = NSRect(x: at.x, y: at.y, width: wide, height: 15)
                return rect.insetBy(dx: 6, dy: 4).contains(box) && box.maxY < water && !taken.contains { $0.intersects(box.insetBy(dx: -4, dy: 0)) }
            }
            note(text, places.first(where: free) ?? places[0])
        }
        NSGraphicsContext.restoreGraphicsState()
    }

    // A small plan of the land as it lies from the beach: the ocean ahead at the top, what is behind at the bottom, and an
    // arrow across it the way the wind blows. The water it comes from is lit.
    func windFrom(_ at: NSPoint, _ toward: CGFloat, _ side: String, _ behind: String) {
        let box = NSRect(x: at.x, y: at.y, width: 46, height: 52)
        NSGraphicsContext.saveGraphicsState()
        NSBezierPath(roundedRect: box, xRadius: 7, yRadius: 7).addClip()
        (side == "ocean" ? rgb(0x2f86c9) : rgb(0x27455e)).setFill()
        NSRect(x: box.minX, y: box.minY, width: box.width, height: 20).fill()
        rgb(0xc9b28a).setFill()
        NSRect(x: box.minX, y: box.minY + 20, width: box.width, height: 12).fill()
        (side == "behind" ? rgb(0xd98e32) : rgb(0x3d5650)).setFill()
        NSRect(x: box.minX, y: box.minY + 32, width: box.width, height: 20).fill()
        NSGraphicsContext.restoreGraphicsState()
        let way = NSPoint(x: sin(toward), y: -cos(toward)), across = NSPoint(x: -way.y, y: way.x)
        func point(_ along: CGFloat, _ off: CGFloat = 0) -> NSPoint {
            NSPoint(x: box.midX + way.x * along + across.x * off, y: box.midY + way.y * along + across.y * off)
        }
        let arrow = NSBezierPath()
        arrow.move(to: point(21))
        for (along, off) in [(7, 9), (7, 3), (-20, 3), (-20, -3), (7, -3), (7, -9)] as [(CGFloat, CGFloat)] {
            arrow.line(to: point(along, off))
        }
        arrow.close()
        arrow.lineWidth = 2.5
        rgb(0x11111b, 0.9).setStroke()
        arrow.stroke()
        rgb(0xffffff).setFill()
        arrow.fill()
    }

    // A windsock on its pole as seen from the beach, a little from above: it leaves the pole the way the wind blows, what
    // is farther out standing higher and smaller (toward 0 is out to sea). Only its tail sags, more in a light air, so
    // that its way still reads; its shadow lies on the sand below, pointing the same way. It stands out from 15 mph.
    func windsock(_ top: NSPoint, _ toward: CGFloat, _ speed: CGFloat, _ ground: CGFloat) {
        let droop = (1 - min(speed / 15, 1)) * 1.1, long: CGFloat = 50
        let right = sin(toward), away = cos(toward)
        let tilt: CGFloat = away >= 0 ? 0.75 : 0.3  // toward the eye it dips less, to stay clear of the pole's foot
        // how far along the ground and how far down the cloth is, at a part of its length
        func reach(_ part: CGFloat) -> (CGFloat, CGFloat) {
            (0..<24).reduce((0, 0)) { sum, i in
                let at = part * (CGFloat(i) + 0.5) / 24, angle = droop * at * at
                return (sum.0 + cos(angle) * part / 24, sum.1 + sin(angle) * part / 24)
            }
        }
        func ring(_ part: CGFloat) -> NSBezierPath {
            let (far, down) = reach(part), size = 1 - 0.3 * away * far, r = (9 - 4.5 * part) * size
            let center = NSPoint(x: top.x + long * far * right * size, y: top.y + long * (down - far * away * tilt) * size)
            // the round opening is turned as the cone is there: a circle seen from its end, a line from the side
            let angle = droop * part * part, dx = right * cos(angle), dy = sin(angle) - away * tilt * cos(angle)
            let flat = max(sqrt(max(1 - dx * dx - dy * dy, 0)), 0.22), turn = NSAffineTransform()
            turn.translateX(by: center.x, yBy: center.y)
            turn.rotate(byRadians: atan2(dy, dx))
            let oval = NSBezierPath(ovalIn: NSRect(x: -r * flat, y: -r, width: r * 2 * flat, height: r * 2))
            oval.transform(using: turn as AffineTransform)
            return oval
        }
        let flat = reach(1).0 * long, shadow = NSBezierPath()
        let tip = NSPoint(x: top.x + flat * right, y: ground - flat * away * tilt * 0.6)
        shadow.move(to: NSPoint(x: top.x - 5 * away, y: ground - 3 * right))
        shadow.line(to: tip)
        shadow.line(to: NSPoint(x: top.x + 5 * away, y: ground + 3 * right))
        shadow.close()
        rgb(0x3a2a1c, 0.42).setFill()
        shadow.fill()
        let ends = (0..<5).map { (CGFloat($0) / 5, CGFloat($0 + 1) / 5) }
        for (i, (a, b)) in away >= 0 ? Array(ends.enumerated().reversed()) : Array(ends.enumerated()) {  // the farthest first
            let color = i % 2 == 0 ? rgb(0xf5793a) : rgb(0xf7f3ea)
            color.setFill()
            for step in 0...12 { ring(a + (b - a) * CGFloat(step) / 12).fill() }
        }
        let end = ring(away >= 0 ? 0 : 1)  // the end that is seen into
        rgb(0x5a2413).setFill()
        end.fill()
        rgb(0xf7f3ea).setStroke()
        end.lineWidth = 1.2
        end.stroke()
    }

    // The same water cut open from the side, the beach on the left: the tide, the waves and the depth in figures, on one scale
    func measure(_ scene: Scene, _ rect: NSRect, _ note: (String, NSPoint, Bool) -> Void, _ bold: (String, NSPoint, Type) -> Void,
                 _ stroke: ([NSPoint], NSColor, CGFloat, [CGFloat]) -> Void) {
        let w = rect.width, x0 = rect.minX
        let ink = rgb(0xeff1f5, 0.85), tint = rgb(0x89dceb)
        NSGradient(starting: rgb(0x223052), ending: rgb(0x11162a))!.draw(in: rect, angle: 90)
        // the year's highest tide reaches the beach's top, the lowest its foot
        let scale = scene.tide.map { CGFloat($0.high - $0.low) } ?? 7
        let asked = scene.waves?.depth.flatMap { Double($0.prefix { $0 != " " }) }.flatMap { $0 > 0 ? CGFloat(min($0, 40)) : nil } ?? 10
        let top = rect.minY + 40 + max(rect.height - 158, 0) * 0.08, foot1 = (rect.maxY - 9 - top) / (max(scale, 1) + asked)
        let foot = top + max(scale, 1) * foot1, floor = foot + asked * foot1
        let shore = x0 + w * 0.42, deep = x0 + w * 0.57
        let ground: [(CGFloat, CGFloat)] = [(x0, top - 15), (x0 + w * 0.35, top - 12), (shore, top), (deep, foot), (x0 + w * 0.7, floor),
                                            (x0 + w, floor + 2)]
        func sand(_ x: CGFloat) -> CGFloat {
            guard let i = ground.indices.dropLast().first(where: { x <= ground[$0 + 1].0 }) else { return ground.last!.1 }
            let (a, b) = (ground[i], ground[i + 1]), t = (x - a.0) / (b.0 - a.0)
            return a.1 + (b.1 - a.1) * (i == 3 ? t * t * (3 - 2 * t) : t)
        }
        // kept on the beach: a height far outside the year's would take seconds to draw
        func height(_ feet: Double) -> CGFloat { min(max(foot - CGFloat(feet - (scene.tide?.low ?? 0)) * foot1, top), foot) }
        func reach(_ y: CGFloat) -> CGFloat { shore + (deep - shore) * (y - top) / (foot - top) }
        let sea = scene.tide.map { height($0.height) } ?? (top + foot) / 2, edge = reach(sea)
        let grow = min(max(w / 420, 1), 1.6)
        let tall = CGFloat(max(scene.waves?.height ?? 0, 0)) * foot1
        let length = CGFloat(min(max((scene.waves?.period ?? 7) * 12, 80), 112)) * grow
        let middle = x0 + w * 0.76  // a trough, with a crest on either side

        // waves of the real height on the scale of the tide, that break where the water is too shallow
        let most = max((sea - rect.minY - 32) / 0.68, 4)  // what stands over them has to fit too
        func size(_ x: CGFloat) -> CGFloat {
            let t = min(max((x - x0 - w * 0.55) / (w * 0.12), 0), 1)
            return min(tall, max(sand(x) - sea, 0) * 0.55 + tall * t * t * (3 - 2 * t), most)
        }
        func crest(_ x: CGFloat) -> CGFloat {  // 0 in a trough, 1 on top
            let turn = (x - middle - length / 2) / length * 2 * .pi, near = 1 - min(max((x - edge) / (w * 0.4), 0), 1)
            return pow((1 + cos(turn + near * 0.5 * sin(turn))) / 2, 1.6 + near * 1.6)  // it leans toward the beach as it nears it
        }
        func surface(_ x: CGFloat) -> CGFloat { sea - size(x) * (crest(x) - 0.32) }
        let xs = Array(stride(from: edge - 4, through: x0 + w + 2, by: 2)), line = xs.map { NSPoint(x: $0, y: surface($0)) }
        func under(_ line: [NSPoint]) -> NSBezierPath {
            let path = NSBezierPath()
            path.move(to: NSPoint(x: line[0].x, y: rect.maxY))
            line.forEach { path.line(to: $0) }
            path.line(to: NSPoint(x: line.last!.x, y: rect.maxY))
            path.close()
            return path
        }
        // the swell behind, then this one
        let behind = xs.map { NSPoint(x: $0, y: sea - size($0) * 0.6 * (crest($0 + length * 0.45) - 0.32) - 3) }
        rgb(0x2a6f95, 0.28).setFill()
        under(behind).fill()
        NSGradient(starting: rgb(0x2a6f95, 0.8), ending: rgb(0x122d52, 0.7))!.draw(in: under(line), angle: 90)
        stroke(line, rgb(0xbfeaf5, 0.9), 1.6, [])
        for i in 0..<5 {  // light falling into the water
            let x = edge + (x0 + w - edge) * (0.12 + 0.2 * CGFloat(i)), ray = NSBezierPath()
            ray.move(to: NSPoint(x: x, y: sea + 6))
            ray.line(to: NSPoint(x: x + 9, y: sea + 6))
            ray.line(to: NSPoint(x: x - 6, y: floor))
            ray.line(to: NSPoint(x: x - 26, y: floor))
            ray.close()
            NSGradient(starting: rgb(0xbfeaf5, 0.09), ending: rgb(0xbfeaf5, 0))!.draw(in: ray, angle: 90)
        }
        if tall > 1 {
            // how the water itself moves: round at the top, smaller and flatter the deeper
            for column in [x0 + w * 0.69, x0 + w * 0.88] {
                for i in 0..<4 {
                    let y = sea + 9 + (floor - sea - 16) * CGFloat(i) / 4, r = max(tall * 0.5, 5) * pow(0.62, CGFloat(i))
                    let high = r * (1 - CGFloat(i) * 0.2)
                    if y + high > sand(column) { break }
                    let orbit = NSBezierPath(ovalIn: NSRect(x: column - r, y: y - high, width: r * 2, height: max(high * 2, 1)))
                    orbit.lineWidth = 0.8
                    rgb(0xbfeaf5, 0.3).setStroke()
                    orbit.stroke()
                    rgb(0xbfeaf5, 0.55).setFill()
                    NSBezierPath(ovalIn: NSRect(x: column - 1.5, y: y - high - 1.5, width: 3, height: 3)).fill()
                }
            }
            for i in 0..<26 {  // spray where it breaks
                let x = edge + 4 + CGFloat(i) * 2.6, r = CGFloat(0.7 + Double(i % 4) * 0.35)
                rgb(0xffffff, 0.7 - CGFloat(i) * 0.02).setFill()
                NSBezierPath(ovalIn: NSRect(x: x, y: surface(x) - 1 - CGFloat((i * 7) % 5), width: r * 2, height: r * 2)).fill()
            }
        }
        if scene.life?.contains("fish") == true {  // a school, over the slope
            for i in 0..<7 {
                let at = NSPoint(x: x0 + w * 0.585 + CGFloat((i * 37) % 62) * grow, y: sea + (floor - sea) * (0.68 + 0.04 * CGFloat((i * 5) % 6)))
                if at.y < sand(at.x) - 8 { creature("fish", at, (9 + CGFloat(i % 3) * 2) * grow, rgb(0xcfeaf5, 0.42)) }
            }
        }
        if scene.life?.contains("jellyfish") == true {
            creature("jellyfish", NSPoint(x: x0 + w - 20, y: min(sea + tall * 0.4 + 24, floor - 40)), 15 * grow, rgb(0xcfeaf5, 0.45))
        }
        let bed = stride(from: x0, through: x0 + w + 2, by: 3).map { NSPoint(x: $0, y: sand($0)) }
        rgb(0x2b2733).setFill()
        under(bed).fill()
        stroke(bed, rgb(0xd9bd94, 0.7), 1.2, [])
        for i in 0..<130 {  // the bed's grain, shells on it, and weed
            let x = x0 + w * CGFloat((i * 61) % 131) / 131, deepness = rect.maxY - sand(x) - 4
            if deepness < 4 { continue }
            rgb(0xd9bd94, 0.18).setFill()
            NSBezierPath(ovalIn: NSRect(x: x, y: sand(x) + 3 + deepness * CGFloat((i * 29) % 97) / 97, width: 1.6, height: 1.6)).fill()
        }
        for (i, part) in ([0.63, 0.73, 0.8, 0.94] as [CGFloat]).enumerated() {
            let x = x0 + w * part
            if i % 2 == 0 {
                for n in -1...1 {
                    let side = CGFloat(n) * 4
                    let weed = NSBezierPath()
                    weed.move(to: NSPoint(x: x + side, y: sand(x + side)))
                    weed.curve(to: NSPoint(x: x + side * 2, y: sand(x) - (13 + CGFloat((n + i) % 2) * 6) * grow),
                               controlPoint1: NSPoint(x: x + side - 6, y: sand(x) - 7), controlPoint2: NSPoint(x: x + side * 2 + 7, y: sand(x) - 10))
                    weed.lineWidth = 1.4
                    rgb(0x5f8f6a, 0.65).setStroke()
                    weed.stroke()
                }
            } else {
                creature("shell", NSPoint(x: x, y: sand(x) - 4), 9 * grow, rgb(0xd9bd94, 0.6))
            }
        }

        func dimension(_ a: NSPoint, _ b: NSPoint) {  // a line with a tick at each end, as on a drawing
            let tick = a.y == b.y ? NSPoint(x: 0, y: 4) : NSPoint(x: 4, y: 0)
            stroke([a, b], ink, 1, [])
            for end in [a, b] {
                stroke([NSPoint(x: end.x - tick.x, y: end.y - tick.y), NSPoint(x: end.x + tick.x, y: end.y + tick.y)], ink, 1, [])
            }
        }
        if let tide = scene.tide {
            // this tide's whole swing as an upright dimension line in the sand; what is left of it is an arrow from the
            // water to the end it is going to, and there stands when it gets there
            let (up, down, x) = (height(tide.to), height(tide.from), x0 + 58), goal = tide.rising ? up : down
            for y in [up, down] {
                let from = y == goal ? x + 20 + self.size(tide.until, .body).width * 1.1 : x + 5
                stroke([NSPoint(x: from, y: y), NSPoint(x: max(reach(y), from), y: y)], ink.withAlphaComponent(0.5), 1, [2, 3])
            }
            dimension(NSPoint(x: x, y: up), NSPoint(x: x, y: down))
            let tip: CGFloat = tide.rising ? 7 : -7, head = NSBezierPath()
            if abs(goal - sea) > 7 { stroke([NSPoint(x: x, y: sea), NSPoint(x: x, y: goal + tip)], tint, 3, []) }
            head.move(to: NSPoint(x: x, y: goal))
            head.line(to: NSPoint(x: x - 5, y: goal + tip))
            head.line(to: NSPoint(x: x + 5, y: goal + tip))
            head.close()
            tint.setFill()
            head.fill()
            let center = (up + down) / 2, high = min(up, center - 17), low = max(down, center + 17)  // a small tide's text spreads
            note(tide.top, NSPoint(x: x - 8, y: high - 7), true)
            note(tide.bottom, NSPoint(x: x - 8, y: low - 7), true)
            bold(tide.until, NSPoint(x: x + 12, y: (tide.rising ? high : low) - 9), .body)
            note(tide.togo, NSPoint(x: x + 12, y: center - 7), false)
            bold(tide.level, NSPoint(x: edge + 1, y: sea - 18), .small)
        }
        if let waves = scene.waves {  // measured where they are drawn
            let (first, second) = (middle - length / 2, middle + length / 2), crest = surface(second), trough = surface(middle)
            let over = crest - 7
            if let apart = waves.length {
                dimension(NSPoint(x: first, y: over), NSPoint(x: second, y: over))
                note(apart, NSPoint(x: middle - CGFloat(apart.count) * 3.4, y: over - 17), false)
            }
            stroke([NSPoint(x: first, y: crest), NSPoint(x: middle, y: crest)], ink.withAlphaComponent(0.5), 1, [2, 3])
            dimension(NSPoint(x: middle, y: crest), NSPoint(x: middle, y: trough))
            note(waves.text, NSPoint(x: middle - CGFloat(waves.text.count) * 3.4, y: trough + 3), false)
            if let every = waves.every, let depth = waves.depth {  // how often they come says most about how the water feels
                let x = stride(from: edge, to: x0 + w * 0.7, by: 1).first { sand($0) >= sea + asked * foot1 } ?? x0 + w * 0.7
                dimension(NSPoint(x: x, y: sea), NSPoint(x: x, y: sand(x)))
                note(depth, NSPoint(x: x - 7, y: sand(x) - 3), true)
                dial(NSPoint(x: middle - 9, y: trough + 33), 9, waves.period / 20, tint)
                bold(every, NSPoint(x: middle + 5, y: trough + 24), .title)
            }
        }
        if let water = scene.water_c {  // on a thermometer standing on the bottom
            let x = x0 + w - 58, bulb = floor - 8, top = bulb - 21
            let tube = NSBezierPath(roundedRect: NSRect(x: x - 3, y: top, width: 6, height: bulb - top), xRadius: 3, yRadius: 3)
            tube.appendOval(in: NSRect(x: x - 5, y: bulb - 5, width: 10, height: 10))
            ink.setFill()
            tube.fill()
            let part = CGFloat(min(max(water / 32, 0.05), 1))
            warmth(water).setFill()
            NSBezierPath(ovalIn: NSRect(x: x - 3.5, y: bulb - 3.5, width: 7, height: 7)).fill()
            NSRect(x: x - 1.5, y: bulb - (bulb - top - 3) * part, width: 3, height: (bulb - top - 3) * part).fill()
            note(String(format: "%.0f\u{b0}C", water), NSPoint(x: x + 9, y: bulb - 11), false)
        }
    }

    // a time is a dial: a stopwatch's face, filled as far as the time goes round it
    func dial(_ center: NSPoint, _ r: CGFloat, _ part: Double, _ color: NSColor) {
        let face = NSBezierPath(ovalIn: NSRect(x: center.x - r, y: center.y - r, width: r * 2, height: r * 2))
        rgb(0x11111b, 0.45).setFill()
        face.fill()
        let slice = NSBezierPath()
        slice.move(to: center)
        slice.appendArc(withCenter: center, radius: r - 2.5, startAngle: -90, endAngle: -90 + 360 * CGFloat(min(max(part, 0.02), 1)))
        slice.close()
        color.setFill()
        slice.fill()
        face.lineWidth = 1.5
        rgb(0xeff1f5, 0.9).setStroke()
        face.stroke()
        let stem = NSBezierPath()
        stem.lineWidth = 2
        stem.move(to: NSPoint(x: center.x, y: center.y - r))
        stem.line(to: NSPoint(x: center.x, y: center.y - r - 3))
        stem.stroke()
    }
}

let arguments = Array(CommandLine.arguments.dropFirst())
guard arguments.count == 4 else {
    FileHandle.standardError.write("usage: desktop-widgets PYTHON collect.py CONFIG.json OUT.json\n".data(using: .utf8)!)
    exit(2)
}
let app = NSApplication.shared
app.setActivationPolicy(.accessory)  // no Dock icon, no menu bar
var window: NSWindow?
let view = BoardView()
// our bar lies over the top of the screen: macOS does not count it out of the visible area
let barHeight = FileManager.default.contents(atPath: arguments[2])
    .flatMap { try? JSONDecoder().decode(Config.self, from: $0) }?.bar_height ?? 0

// One window over the main screen's visible area below the bar, remade when the displays change
func layout() {
    window?.orderOut(nil)
    window = nil
    guard let screen = NSScreen.screens.first else { return }
    var area = screen.visibleFrame
    area.size.height = min(area.maxY, screen.frame.maxY - barHeight) - area.minY
    let made = NSWindow(contentRect: area, styleMask: .borderless, backing: .buffered, defer: false)
    made.level = NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.desktopIconWindow)) + 1)
    made.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle]
    made.backgroundColor = .clear
    made.isOpaque = false
    made.hasShadow = false
    made.ignoresMouseEvents = true
    made.contentView = view
    made.orderFront(nil)
    window = made
}
func reload() {
    if let data = FileManager.default.contents(atPath: arguments[3]) {
        do {
            view.board = try JSONDecoder().decode(Board.self, from: data)
        } catch {
            FileHandle.standardError.write("\(arguments[3]): \(error)\n".data(using: .utf8)!)
        }
    }
    view.needsDisplay = true
}
var collector: Process?
var started = Date()
func collect() {
    if let running = collector, running.isRunning {  // a slow fetch: not a second one beside it
        if Date().timeIntervalSince(started) > 90 { running.terminate() }  // hung: the next minute starts anew
        return
    }
    started = Date()
    let process = Process()
    process.executableURL = URL(fileURLWithPath: arguments[0])
    process.arguments = ["-I", arguments[1], arguments[2], arguments[3]]
    process.terminationHandler = { _ in DispatchQueue.main.async { reload() } }
    do {
        try process.run()
    } catch {
        FileHandle.standardError.write("\(arguments[0]): \(error.localizedDescription)\n".data(using: .utf8)!)
    }
    collector = process
}

layout()
reload()
collect()
NotificationCenter.default.addObserver(forName: NSApplication.didChangeScreenParametersNotification, object: nil,
                                       queue: .main) { _ in layout() }
Timer.scheduledTimer(withTimeInterval: 60, repeats: true) { _ in
    collect()
    view.needsDisplay = true  // also when nothing new comes: "Not updated"
}
app.run()
