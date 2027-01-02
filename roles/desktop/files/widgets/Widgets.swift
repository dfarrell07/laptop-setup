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
    var hours: [Hour]?, sun: [Crossing]?  // over a tide, with the weather: every third hour and the sun's crossings
    var datum: Bool?  // ours: no tide reading says what the heights are, so the chart does
}
struct Hour: Decodable {
    let at: Double; let temp: String; let icon: String; let mph: String?; let from: Double?; let shore: String?; let rain: Double?
    let gust: String?, fog: Bool?, low_vis: Bool?, thunder: Bool?
}
struct Crossing: Decodable {  // [time, 1 when it rises, what to write]
    let at: Double; let rises: Bool; let text: String
    init(from decoder: Decoder) throws {
        var parts = try decoder.unkeyedContainer()
        at = try parts.decode(Double.self)
        rises = try parts.decode(Int.self) == 1
        text = try parts.decode(String.self)
    }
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
    var text: String?; let at: Double?, lit: Double?, limb: Double?, rise: Double?, past: [[[Double]]]?, ahead: [[[Double]]]?
}
struct Air: Decodable { let text: String; let detail: String; let cloud: Double; let kind: String; let heavy: Bool }
// toward: the way it blows, 0 straight out to sea; bugs: it brings biting insects
struct Wind: Decodable { let speed: Double; let text: String; let toward: Double?; let bugs: Bool? }
struct Sighting: Decodable { let icon: String; let chance: Double }
struct Waves: Decodable { let height: Double; let period: Double; let text: String; let every: String?, length: String?, depth: String?; let offshore: Double?, far: String?, breaks: Double? }
struct Tide: Decodable {
    let height: Double, low: Double, high: Double, from: Double; var to: Double?; let rising: Bool
    let top: String, bottom: String, level: String; var togo: String?, until: String?
    let station: String?, at: Double?, estimated: Bool?
    var caption: String { "Predicted ft MLLW" + (estimated == true ? " \u{b7} estimated" : "") }
}
// "3h 10m", "45m", as collect.py writes it
func countdown(_ seconds: Double) -> String {
    let minutes = Int(min(max(0, seconds), 1e9)) / 60  // a wild time would trap Int()
    return minutes >= 60 ? "\(minutes / 60)h \(String(format: "%02d", minutes % 60))m" : "\(minutes)m"
}
// where the water stands when the turns are too gappy to say which way it is going
struct Waterline: Decodable { let height: Double, low: Double, high: Double }
struct Scene: Decodable {
    var sun: Body?, moon: Body?, air: Air?, wind: Wind?, waves: Waves?, water_c: Double?, water: Season?
    var tide: Tide?, life: [Sighting]?, shore_faces: Double?, waterline: Waterline?
    var stands: Waterline? { tide.map { Waterline(height: $0.height, low: $0.low, high: $0.high) } ?? waterline }
}
// color: that of the detail
struct Card: Decodable { let title: String; var rows: [Row]; let column: Int?; var detail: String?, color: String?; var scene: Scene?; var bare: Bool?; var compacted: Bool? }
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
    var scenic: CGFloat { max(min(max(bounds.width * 0.27, narrow), 660), bounds.width - narrow - wide - gap * 2) }
    // what a note under an animal's name has for its one line: the card less its padding and the picture
    var noteRoom: CGFloat { scenic - pad * 2 - 42 }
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
        if let chart = row.chart {  // a sea's strip has "now" under its clock
            return (chart.hours.map { (chart.kind == "sea" ? 124 : 110) + stripExtra($0) } ?? (chart.kind == "sea" ? 68 : 62)) + (chart.datum == true ? 16 : 0)
        }
        if let legend = row.legend { return CGFloat(places(legend, width).last!.y) + 28 }
        if row.season != nil {  // its note takes the lines it needs
                return row.tall == true ? 22 + wrapped(row.note ?? "", .small, width - 46) : 21
            }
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
    // what the strip needs over the usual: a line for the key, and one for gusts, fog and visibility
    func stripExtra(_ hours: [Hour]) -> CGFloat {
        let key = hours.contains { $0.mph != nil || $0.gust != nil || $0.shore == "on" || $0.shore == "off" }
        let third = hours.contains { $0.gust != nil || $0.fog == true || $0.low_vis == true }
        return (key ? 14 : 0) + (third ? 14 : 0)
    }

    // The beach to come in one slim, quiet band, time running left to right: the weather every third hour, the wind (the
    // arrow points where it blows, north up), the sea's rise and fall with its turns, and the clock. Nights are shaded.
    func beachDay(_ chart: Chart, _ hours: [Hour], _ rect: NSRect) {
        guard chart.end > chart.start else { return }
        func x(_ time: Double) -> CGFloat { rect.minX + rect.width * CGFloat((time - chart.start) / (chart.end - chart.start)) }
        var base = rect.minY  // the top of the columns; all under them moves down by what they add
        let extra = stripExtra(hours)
        let rect = NSRect(x: rect.minX, y: rect.minY + extra, width: rect.width, height: rect.height - extra)
        let plot = NSRect(x: rect.minX, y: rect.minY + 47, width: rect.width, height: 28), foot = rect.minY + 90
        let sun = chart.sun ?? [], water = rgb(0x8fc7d8), now = Date().timeIntervalSince1970
        var dark = sun.first?.rises == true ? chart.start : nil  // a night from a setting to the next rising
        var nights: [(Double, Double)] = []
        for crossing in sun {
            if crossing.rises, let from = dark { nights.append((from, crossing.at)) }
            dark = crossing.rises ? nil : crossing.at
        }
        if let from = dark { nights.append((from, chart.end)) }
        rgb(0x000000, 0.22).setFill()
        for (from, to) in nights {
            NSBezierPath(roundedRect: NSRect(x: x(from), y: rect.minY + 31, width: x(to) - x(from), height: foot - rect.minY - 31),
                         xRadius: 5, yRadius: 5).fill()
        }
        let sand = rgb(0xcbb08e), warn = rgb(0xf9e2af)
        func wide(_ s: String) -> CGFloat { s.isEmpty ? 0 : ceil(size(s, .small).width * 1.06) + 2 }
        let wind = hours.contains { $0.mph != nil }, gusts = hours.contains { $0.gust != nil }
        let shore = hours.contains { $0.shore == "on" || $0.shore == "off" }
        if wind || gusts || shore {  // the units, and the key to the arrows' colors: blown from the sea, or out to it
            let parts = [wind ? "wind" : nil, gusts ? "gust" : nil].compactMap { $0 }.joined(separator: " / ")
            let units = (wind ? "N\u{2191} \u{b7} " : "") + (parts.isEmpty ? "" : parts + " mph")
            let on = wide("onshore"), off = wide("offshore"), key = on + off + 6
            let keyed = shore && wide(units) + 10 + key <= rect.width
            if !units.isEmpty {
                text(units, NSRect(x: rect.minX, y: base, width: rect.width - (keyed ? key + 6 : 0), height: 13), .small, dim)
            }
            if keyed {
                text("onshore", NSRect(x: rect.maxX - key, y: base, width: on, height: 13), .small, water)
                text("offshore", NSRect(x: rect.maxX - off, y: base, width: off, height: 13), .small, sand)
            }
            base += 14
        }
        // each column: how much its warning matters, where its time is, the room it takes, and that of its warning alone
        var columns: [(hour: Hour, rank: Int, px: CGFloat, ink: CGFloat, warning: String, glyph: CGFloat)] = []
        for hour in hours {
            if let rain = hour.rain, rain >= 0.3 {  // the likelier, the taller
                water.withAlphaComponent(0.3).setFill()
                NSRect(x: max(x(hour.at) - 2, rect.minX), y: foot - CGFloat(rain) * 16, width: 4, height: CGFloat(rain) * 16).fill()
            }
            let warning = hour.fog == true ? "Fog" : hour.low_vis == true ? "Vis\u{2193}" : ""
            let rank = hour.thunder == true ? 2 : warning.isEmpty ? 0 : 1
            if hour.at < now {  // weather already past, but for warnings and gusts of a block still running
                // the block ends by the wall clock, also across a daylight saving change
                var end = Calendar.current.dateComponents([.year, .month, .day, .hour, .minute], from: Date(timeIntervalSince1970: hour.at))
                end.hour! += 3 - end.hour! % 3
                if (rank == 0 && hour.gust == nil) || (Calendar.current.date(from: end)?.timeIntervalSince1970 ?? 0) <= now { continue }
            }
            let gustX = max(17, wide(warning) + 1)
            let ink = max(17 + max(wide(hour.temp), wide(hour.mph ?? "")), hour.gust.map { gustX + wide($0) } ?? wide(warning))
            columns.append((hour, rank, x(hour.at), ink, warning, warning.isEmpty ? 14 : wide(warning)))
        }
        // warnings are packed from the right first, so that crowding never loses one
        var placed: [Int: (left: CGFloat, right: CGFloat, compact: Bool)] = [:]
        var right = rect.maxX, earliest = rect.minX + columns.filter { $0.rank > 0 }.reduce(0) { $0 + $1.glyph }
        for (i, column) in columns.enumerated().reversed() where column.rank > 0 {
            earliest -= column.glyph
            let left = max(rect.minX, min(max(column.px, earliest), right - column.glyph))
            placed[i] = (left, left + column.glyph, true)
            right = left
        }
        // then whole readings fit around them, thunder first
        for rank in [2, 1, 0] {
            for (i, column) in columns.enumerated() where column.rank == rank && column.ink <= rect.width {
                let left = max(rect.minX, min(column.px, rect.maxX - column.ink)), end = left + max(36, column.ink)
                if !placed.contains(where: { $0.key != i && left < $0.value.right && $0.value.left < end }) {
                    placed[i] = (left, end, false)
                }
            }
        }
        for (i, spot) in placed.sorted(by: { $0.key < $1.key }) {
            let (hour, left, warning) = (columns[i].hour, spot.left, columns[i].warning)
            if hour.thunder == true {
                let bolt = NSBezierPath()
                bolt.move(to: NSPoint(x: left + 7, y: base + 1))
                for (px, py) in [(14, 1), (9, 7), (13, 7), (3, 16), (6, 9), (2, 9)] as [(CGFloat, CGFloat)] {
                    bolt.line(to: NSPoint(x: left + px, y: base + py))
                }
                warn.setFill()
                bolt.fill()
            } else if !spot.compact && !hour.icon.isEmpty {
                icon(hour.icon, NSRect(x: left, y: base, width: 15, height: 15), 9)
            }
            if !warning.isEmpty {
                text(warning, NSRect(x: left, y: base + 28, width: wide(warning), height: 13), .small, warn)
            }
            if spot.compact { continue }
            if !hour.temp.isEmpty {
                text(hour.temp, NSRect(x: left + 17, y: base, width: wide(hour.temp), height: 13), .small, plain)
            }
            if let gust = hour.gust {
                text(gust, NSRect(x: left + max(17, wide(warning) + 1), y: base + 28, width: wide(gust), height: 13), .small, plain)
            }
            guard let mph = hour.mph else { continue }
            let color = hour.shore == "on" ? water : hour.shore == "off" ? sand : dim
            let turn = CGFloat(((hour.from ?? 0) + 180) * .pi / 180), middle = NSPoint(x: left + 7, y: base + 21.5)
            func point(_ ahead: CGFloat, _ side: CGFloat) -> NSPoint {
                NSPoint(x: middle.x + ahead * sin(turn) + side * cos(turn), y: middle.y - ahead * cos(turn) + side * sin(turn))
            }
            let arrow = NSBezierPath()
            arrow.move(to: point(5, 0))
            for corner in [point(-4, 3), point(-2, 0), point(-4, -3)] { arrow.line(to: corner) }
            if hour.from != nil && mph != "0" {
                color.setFill()
                arrow.fill()
            }
            text(mph, NSRect(x: left + 17, y: base + 14, width: wide(mph), height: 13), .small, color)
        }
        func at(_ time: Double, _ value: Double) -> NSPoint {
            let up = chart.high > chart.low ? (value - chart.low) / (chart.high - chart.low) : 0.5
            return NSPoint(x: x(time), y: plot.maxY - plot.height * CGFloat(up))
        }
        NSGraphicsContext.saveGraphicsState()
        NSBezierPath(rect: rect).addClip()
        for run in chart.runs.map({ $0.filter { $0.count > 1 } }) where run.count > 1 {
            let line = NSBezierPath()
            line.move(to: at(run[0][0], run[0][1]))
            run.dropFirst().forEach { line.line(to: at($0[0], $0[1])) }
            let under = line.copy() as! NSBezierPath
            under.line(to: NSPoint(x: x(run.last![0]), y: plot.maxY + 4))
            under.line(to: NSPoint(x: x(run[0][0]), y: plot.maxY + 4))
            NSGradient(starting: water.withAlphaComponent(0.2), ending: water.withAlphaComponent(0.02))!.draw(in: under, angle: 90)
            line.lineWidth = 1.4
            line.lineJoinStyle = .round
            water.setStroke()
            line.stroke()
            for (a, b) in zip(run, run.dropFirst()) where a[0] <= now && now < b[0] {
                let spot = at(now, a[1] + (b[1] - a[1]) * (now - a[0]) / (b[0] - a[0]))
                plain.setFill()
                NSBezierPath(ovalIn: NSRect(x: spot.x - 3, y: spot.y - 3, width: 6, height: 6)).fill()
            }
        }
        NSGraphicsContext.restoreGraphicsState()
        // each turn: its time and height, over a high and under a low
        for mark in chart.marks where mark.at >= now {
            let point = at(mark.at, mark.value), high = mark.text.hasPrefix("High")
            water.setFill()
            NSBezierPath(ovalIn: NSRect(x: point.x - 2, y: point.y - 2, width: 4, height: 4)).fill()
            let when = String(mark.text.split(separator: " ").last ?? ""), feet = mark.detail ?? ""
            let first = ceil(size(when, .small).width * 1.06), wide = first + 4 + ceil(size(feet, .small).width) + 2
            let left = min(max(point.x - wide / 2, rect.minX), rect.maxX - wide)
            let y = high ? point.y - 16 : point.y + 3
            text(when, NSRect(x: left, y: y, width: first, height: 13), .small, plain, bold: true)
            text(feet, NSRect(x: left + first + 4, y: y, width: wide - first - 4, height: 13), .small, dim)
        }
        // the clock: the sun's rising and setting first, then each sixth hour where there is room, midnight by its day
        var taken: [NSRect] = []
        func clock(_ written: String, _ time: Double, _ color: NSColor) {
            let wide = ceil(size(written, .small).width) + 2
            let slot = NSRect(x: min(max(x(time) - wide / 2, rect.minX), rect.maxX - wide), y: foot + 1, width: wide, height: 13)
            if taken.contains(where: { $0.insetBy(dx: -4, dy: 0).intersects(slot) }) { return }
            taken.append(slot)
            text(written, slot, .small, color, align: .center)
        }
        if chart.kind == "sea" && chart.start <= now && now <= chart.end {
            let here = x(now), before = here + 27 > rect.maxX
            plain.withAlphaComponent(0.55).setFill()
            NSRect(x: here - 0.5, y: plot.minY, width: 1, height: plot.height).fill()
            text("now", NSRect(x: before ? here - 27 : here + 3, y: rect.minY + 104, width: 24, height: 13), .small, plain,
                 align: before ? .right : .left)
        }
        for crossing in sun { clock(crossing.text, crossing.at, rgb(0xcbbd8e)) }
        let day = DateFormatter()
        day.dateFormat = "EEE"
        for hour in hours {
            let date = Date(timeIntervalSince1970: hour.at), part = Calendar.current.component(.hour, from: date)
            if part % 6 == 0 { clock(part == 0 ? day.string(from: date) : "\(part)h", hour.at, dim) }
        }
    }

    func draw(_ chart: Chart, _ rect: NSRect) {
        var chart = chart, rect = rect
        if chart.datum == true {
            text("Predicted ft MLLW", NSRect(x: rect.minX, y: rect.minY, width: rect.width, height: 15), .small, dim)
            (rect.origin.y, rect.size.height, chart.datum) = (rect.minY + 16, rect.height - 16, nil)
        }
        if let hours = chart.hours { return beachDay(chart, hours, rect) }
        let heat = chart.kind == "heat", sea = chart.kind == "sea"
        // a board that is wrong draws less, never stops the viewer
        guard chart.end > chart.start else { return }
        let runs = chart.runs.map { $0.filter { $0.count > 1 } }.filter { !$0.isEmpty }
        let plot = heat ? NSRect(x: rect.minX + 10, y: rect.minY + 16, width: rect.width - 20, height: rect.height - 16 - 14)
            : rect.insetBy(dx: 0, dy: 18)  // a line above and below the tide, clear of the turn dots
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
        var nowLabel = NSRect.zero
        if sea && now < chart.end {
            plain.withAlphaComponent(0.55).setFill()
            NSRect(x: here - 0.5, y: plot.minY, width: 1, height: plot.height).fill()
            for run in runs {
                for (a, b) in zip(run, run.dropFirst()) where a[0] <= now && now < b[0] {
                    let spot = at(now, a[1] + (b[1] - a[1]) * (now - a[0]) / (b[0] - a[0]))
                    plain.setFill()
                    NSBezierPath(ovalIn: NSRect(x: spot.x - 3.5, y: spot.y - 3.5, width: 7, height: 7)).fill()
                    // beside the line, at the end of it the water is not
                    let y = spot.y < plot.midY ? rect.maxY - 15 : rect.minY
                    nowLabel = NSRect(x: here - 28, y: y, width: 24, height: 15)
                    text("now", nowLabel, .small, plain, align: .right)
                }
            }
        }
        // Highs and lows have separate rows. Push neighbors apart, then back up from the right edge.
        if sea {
            let gap: CGFloat = 6
            for high in [true, false] {
                let y = high ? rect.minY : rect.maxY - 15
                var left = y == nowLabel.minY && !nowLabel.isEmpty ? nowLabel.maxX + 4 : rect.minX
                var labels: [(mark: Mark, first: CGFloat, slot: NSRect)] = []
                for mark in chart.marks where mark.at >= now && mark.text.hasPrefix("High") == high {
                    let point = at(mark.at, mark.value)
                    ink.setFill()
                    NSBezierPath(ovalIn: NSRect(x: point.x - 2.5, y: point.y - 2.5, width: 5, height: 5)).fill()
                    let first = ceil(size(mark.text, .small).width * 1.06)
                    let wide = first + gap + ceil(size(mark.detail ?? "", .small).width) + 2
                    let slot = NSRect(x: max(point.x - wide / 2, left), y: y, width: wide, height: 15)
                    labels.append((mark, first, slot))
                    left = slot.maxX + gap
                }
                var right = rect.maxX
                for (mark, first, slot) in labels.reversed() {
                    let x = min(slot.minX, right - slot.width)
                    text(mark.text, NSRect(x: x, y: y, width: first, height: 15), .small, plain, bold: true)
                    text(mark.detail ?? "", NSRect(x: x + first + gap, y: y, width: slot.width - first - gap, height: 15), .small, dim)
                    right = x - gap
                }
            }
            return
        }
        var taken = NSRect.zero  // where the text before stands
        for mark in chart.marks {
            let point = at(mark.at, mark.value)
            // the hour every six, and the temperature where the curve turns: the warmest and the coldest
            let slot = NSRect(x: min(max(point.x - 18, rect.minX), rect.maxX - 36), y: 0, width: 36, height: 14)
            // under each mark the sky of its three hours, beside the hour where one is written
            let labelled = mark.detail.flatMap({ Int($0) }).map { $0 % 6 == 0 } ?? false
            if labelled {
                text(mark.detail ?? "", slot.offsetBy(dx: mark.icon == nil ? 0 : 7, dy: rect.maxY - 11), .small, dim, align: .center)
            }
            if let symbol = mark.icon {
                let left = min(max(point.x - (labelled ? 14 : 6), rect.minX), rect.maxX - (labelled ? 31 : 12))
                icon(symbol, NSRect(x: left, y: rect.maxY - 10, width: 12, height: 12), 9, color: dim)
            }
            if mark.value == chart.marks.map(\.value).max() || mark.value == chart.marks.map(\.value).min() {
                let spot = slot.offsetBy(dx: 0, dy: point.y - 17)
                if taken.intersects(spot) { continue }
                taken = spot
                text(mark.text, spot, .small, plain, align: .center)
            }
        }
    }

    func detailWidth(_ detail: String, _ type: Type) -> CGFloat {
        detail.isEmpty ? 0 : 12 + size(detail, type).width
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
            let taken = detailWidth(detail, beside)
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
            let end = rect.maxX - 14, from = seasonStart(rect), to = end - 90, y = rect.minY + line - 1
            text(columns[0], NSRect(x: from - 60, y: y, width: 51, height: 15), .small, dim, align: .right)
            text(columns[1], NSRect(x: from - 7, y: y, width: to - from + 14, height: 15), .small, dim, align: .center)
            text(columns[2], NSRect(x: to + 9, y: y, width: 36, height: 15), .small, dim)
            text(columns[3], NSRect(x: end - 46, y: y, width: 46, height: 15), .small, plain, bold: true, align: .right)
        }
        if let chart = row.chart {
            draw(chart, NSRect(x: rect.minX, y: rect.minY, width: rect.width, height: rect.height - 8))
        }
        if let left = row.left {  // a meter: the part left, and a tick at the target pace
            let full = NSRect(x: rect.minX, y: rect.minY + 20, width: rect.width, height: 7)
            track.setFill()
            bar(full).fill()
            color.setFill()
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

    // Leave room for the high, the current chance and at least 36 points of track.
    func seasonStart(_ rect: NSRect) -> CGFloat { min(rect.minX + 280, rect.maxX - 140) }

    // An animal: its chance now on a line from the year's lowest to its highest, and in figures
    func draw(_ season: Season, _ row: Row, _ rect: NSRect) {
        let tint = rgb(0x89dceb), tall = row.tall == true, y = rect.minY
        let picture = NSRect(x: rect.minX, y: y, width: 36, height: tall ? 34 : 18)
        var start = rect.minX + 26
        if let name = row.icon {
            if species(name, picture) {
                start = picture.maxX + 6
            } else {
                let spot = NSRect(x: rect.minX, y: y, width: 18, height: 17)
                if !creature(name, NSPoint(x: spot.midX, y: spot.midY), 14, tint) { icon(name, spot, 12, color: tint) }
            }
        }
        let from = seasonStart(rect)
        text(row.text, NSRect(x: start, y: y, width: from - 48 - start, height: line), .body, plain)
        let end = rect.maxX - 14
        text(season.text, NSRect(x: end - 46, y: y, width: 46, height: line), .body, plain, bold: true, align: .right)
        if season.high > season.low {  // a year of one number has no range to show
            let way = season.trend > 0 ? "arrow.up" : season.trend < 0 ? "arrow.down" : "minus"  // minus: about steady
            icon(way, NSRect(x: end + 3, y: y + 3, width: 11, height: 12), 8, color: dim)
            let bar = NSRect(x: from, y: y + 7, width: end - 90 - from, height: 3)
            text(season.least, NSRect(x: bar.minX - 45, y: y + 2, width: 36, height: 15), .small, dim, align: .right)
            text(season.most, NSRect(x: bar.maxX + 9, y: y + 2, width: 36, height: 15), .small, dim)
            track.setFill()
            self.bar(bar).fill()
            let part = min(max((season.now - season.low) / (season.high - season.low), 0), 1)
            let mark = NSRect(x: bar.minX + bar.width * CGFloat(part) - 4.5, y: bar.midY - 4.5, width: 9, height: 9)
            (part >= 0.8 ? colors["good"]! : tint).setFill()  // near its best of the year
            NSBezierPath(ovalIn: mark).fill()
        }
        if tall, let note = row.note {
            text(note, NSRect(x: start, y: y + 18, width: rect.maxX - start, height: rect.maxY - y - 18), .small, dim, wrap: true)
        }
    }

    // of what stands over the rows: the title, or the picture that holds it
    var stretch: CGFloat = 0  // what the lists leave of the column: the picture takes it
    func head(_ card: Card) -> CGFloat {
        if card.scene != nil { return min(max(bounds.height * 0.35, 424), 600) + stretch + above(card) }
        return card.bare == true ? pad - 6 : pad + 24
    }

    // the space over the warnings that lead a picture
    func above(_ card: Card) -> CGFloat { card.scene != nil && alerts(card) > 0 ? pad : 0 }

    // What a board says of the time is said as of now: a collector that fails leaves the last one up.
    func current(_ card: Card, _ now: Double) -> Card {
        var card = card
        for (path, name) in [(\Scene.sun, "sun"), (\Scene.moon, "moon")] {
            guard let body = card.scene?[keyPath: path], let at = body.at else { continue }
            card.scene?[keyPath: path]?.text = at <= now ? nil : "\(name)\(body.below ? "rise" : "set") \(countdown(at - now))"
        }
        if let tide = card.scene?.tide, let at = tide.at {
            if at <= now {
                card.scene?.tide?.to = nil
                card.scene?.tide?.until = nil
                card.scene?.tide?.togo = nil
            } else { card.scene?.tide?.until = "\(tide.rising ? "high" : "low") water in \(countdown(at - now))" }
        }
        if card.scene?.tide == nil {
            for i in card.rows.indices where card.rows[i].chart?.kind == "sea" { card.rows[i].chart?.datum = true }
        }
        return card
    }

    func height(_ card: Card, _ width: CGFloat) -> CGFloat {
        card.rows.reduce(head(card) + pad) { $0 + height($1, width - pad * 2) }
    }

    // a warning, or on the beach a dim notice of what was not checked or is not known (a dim heading has a detail)
    func alarming(_ row: Row) -> Bool { row.color == "warn" || row.color == "bad" || (row.color == "dim" && (row.detail ?? "").isEmpty) }
    func alerts(_ card: Card) -> Int {
        let beach = card.scene != nil || card.compacted == true
        return card.rows.prefix { alarming($0) && (beach || $0.color != "dim") }.count
    }

    // Without the picture, put current conditions after the alerts and before the other beach notes.
    func compact(_ card: Card, _ width: CGFloat) -> Card {
        guard let scene = card.scene else { return card }
        var small = card
        small.scene = nil
        small.compacted = true  // still the beach: its dim notices stay alerts
        var summary: [Row] = []
        let now = [scene.air?.text, scene.wind?.text].compactMap { $0 }.joined(separator: " · ")
        if let air = scene.air, let wind = scene.wind,
           size(now, .body).width + detailWidth(air.detail, .body) > width - 2 * pad {
            summary.append(Row(text: air.text, detail: air.detail))
            summary.append(Row(text: wind.text))
        } else if !now.isEmpty {
            summary.append(Row(text: now, detail: scene.air?.detail))
        }
        if let tide = scene.tide {
            summary.append(Row(text: tide.caption, detail: tide.level))
            if tide.until != nil || tide.station != nil { summary.append(Row(text: tide.until ?? "", detail: tide.station)) }
        }
        let sea = [scene.waves?.text, scene.waves?.every].compactMap { $0 }.filter { !$0.isEmpty }
        if !sea.isEmpty { summary.append(Row(text: "model seas " + sea.joined(separator: " \u{b7} "))) }
        if let water = scene.water_c {
            summary.append(Row(text: String(format: "Modelled water %.0f\u{b0}C", water) + (water <= 15 ? " \u{b7} cold water" : "")))
        }
        small.rows.insert(contentsOf: summary, at: alerts(card))
        return small
    }

    // the card with the rows that fit in h, the last line counting the others; none when no row would be under its title
    func cut(_ card: Card, _ width: CGFloat, to h: CGFloat) -> Card? {
        if height(card, width) <= h { return card }
        let minimum = head(card) + pad + line
        var used = minimum
        let rows = Array(card.rows.prefix { used += height($0, width - pad * 2); return used <= h })
        // The calendar can leave less room than the screen height suggests. Keep alerts and the tide ahead of the picture.
        let tide = card.rows.dropFirst(rows.count).contains { $0.chart?.kind == "sea" }
        if card.scene != nil && (minimum > h || rows.count < alerts(card) || tide) {
            return cut(compact(card, width), width, to: h)
        }
        if rows.isEmpty && card.scene == nil { return nil }  // a picture says something by itself
        var part = card
        part.rows = rows + [Row(text: "and \(card.rows.count - rows.count) more", color: "dim")]
        return part
    }

    // Where each card goes: each stays in its own column, so a card too high for it is cut.
    func arrange(_ cards: [Card]) -> [(Card, NSRect)] {
        var placed: [(Card, NSRect)] = []
        var cards = cards.map { current($0, Date().timeIntervalSince1970) }
        stretch = 0
        // the beach's warnings all lead its rows: a cut takes the last ones
        for i in cards.indices where cards[i].scene != nil {
            cards[i].rows = cards[i].rows.filter(alarming) + cards[i].rows.filter { !alarming($0) }
        }
        if bounds.height < 800 { cards = cards.map { compact($0, scenic) } }
        // edge to edge: no margin around the columns, only a gap between them
        let beside = bounds.width - scenic - narrow - gap * 2, three = beside >= 600  // else too narrow to read a list in
        let middle = min(wide, three ? beside : beside + narrow + gap)
        let start: CGFloat = 0
        let first = three && !cards.contains { $0.column == 2 } ? bounds.width - narrow - gap : scenic  // nothing waits: no hole
        var weather = cards.filter { $0.column == nil }
        let waiting = cards.filter { $0.column == 2 }
        let agents = cards.filter { $0.column == 3 }
        // Drop spare animals from the bottom before dropping any notes.
        func over(_ cards: [Card]) -> Bool { cards.reduce(0) { $0 + height($1, first) + gap } - gap > bounds.height }
        for i in weather.indices {
            let noted = weather[i].rows.indices.filter { weather[i].rows[$0].season != nil && weather[i].rows[$0].note != nil }
            for j in noted { weather[i].rows[j].tall = true }
            while over(weather), let last = weather[i].rows.lastIndex(where: { $0.spare == true }) { weather[i].rows.remove(at: last) }
            for j in weather[i].rows.indices.reversed() where over(weather) { weather[i].rows[j].tall = nil }
        }
        if weather.count == 1, weather[0].scene != nil {
            stretch = max(0, bounds.height - height(weather[0], first))
        }
        var y: CGFloat = 0
        func stack(_ cards: [Card], _ x: CGFloat, _ width: CGFloat) {  // each may take what the later ones leave of an even share
            for (i, card) in cards.enumerated() {
                let room = bounds.height - y, share = room / CGFloat(cards.count - i)
                let later = cards.dropFirst(i + 1).reduce(0) { $0 + min(height($1, width), share) + gap }
                // a short screen has no picture left on the card by now, so the warnings themselves say which card it is
                let warned = alerts(card) == 0 ? 0 : card.rows.prefix(alerts(card)).reduce(pad + 24 + pad + line) { $0 + height($1, width - pad * 2) }
                guard let part = cut(card, width, to: min(height(card, width), max(room - later, min(warned, room)))),
                      height(part, width) <= room else { continue }  // never off the screen
                placed.append((part, NSRect(x: x, y: y, width: width, height: height(part, width))))
                y += height(part, width) + gap
            }
        }
        stack(weather, start, first)
        y = 0
        let x = start + first + gap
        if three {
            for card in waiting {  // the whole height, its notes on two lines where that has room for them
                var large = card
                let full = NSRect(x: x, y: 0, width: middle, height: bounds.height)
                for i in large.rows.indices where card.rows[i].name != nil {
                    large.rows[i].tall = true
                    if height(large, middle) > full.height { large.rows[i].tall = card.rows[i].tall }
                }
                if let fits = cut(large, middle, to: full.height) { placed.append((fits, full)) }
            }
            stack(agents, waiting.isEmpty ? x : x + middle + gap, narrow)  // nothing waits: at the right edge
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
            // warnings lead a picture: they are drawn over it, and the title and its detail go down with it
            let leading = card.scene == nil ? 0 : alerts(card)
            var over = rect.minY + above(card)
            for row in card.rows.prefix(leading) {
                let high = height(row, rect.width - pad * 2)
                draw(row, NSRect(x: rect.minX + pad, y: over, width: rect.width - pad * 2, height: high))
                over += high
            }
            let below = title.offsetBy(dx: 0, dy: leading > 0 ? over - rect.minY : 0)
            if let scene = card.scene {
                let high = head(card) - above(card) - 10
                draw(scene, NSRect(x: rect.minX, y: leading > 0 ? over : rect.minY, width: rect.width, height: high))
                label(card.title, below, .title, bold: true)
            } else if card.bare != true {
                text(card.title, title, .title, rgb(0x89b4fa), bold: true)
            }
            text(card.detail ?? "", below, .body, card.color.flatMap { colors[$0] } ?? dim, align: .right)
            var top = rect.minY + head(card) + (over - rect.minY - above(card))
            for row in card.rows.dropFirst(leading) {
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

    // Field marks in a 36 by 28 box, with room for the note beside it. The beach itself uses creature below.
    func species(_ name: String, _ rect: NSRect) -> Bool {
        NSGraphicsContext.saveGraphicsState()
        defer { NSGraphicsContext.restoreGraphicsState() }
        let scale = min(rect.width / 36, rect.height / 28), transform = NSAffineTransform()
        transform.translateX(by: rect.midX - 18 * scale, yBy: rect.midY - 14 * scale)
        transform.scale(by: scale)
        transform.concat()

        // Start with vertices. Subsequent groups of six give a cubic (two controls and the end).
        func paint(_ color: UInt32, _ parts: [CGFloat]..., stroke: CGFloat = 0) {
            let path = NSBezierPath()
            for (index, part) in parts.enumerated() {
                if index > 0 && part.count == 6 {
                    path.curve(to: NSPoint(x: part[4], y: part[5]), controlPoint1: NSPoint(x: part[0], y: part[1]),
                               controlPoint2: NSPoint(x: part[2], y: part[3]))
                } else {
                    for i in stride(from: 0, to: part.count, by: 2) {
                        let p = NSPoint(x: part[i], y: part[i + 1])
                        if index == 0 && i == 0 { path.move(to: p) } else { path.line(to: p) }
                    }
                }
            }
            rgb(color).set()
            if stroke == 0 { path.fill() }
            else {
                path.lineCapStyle = .round
                path.lineJoinStyle = .round
                path.lineWidth = stroke
                path.stroke()
            }
        }
        func oval(_ color: UInt32, _ x: CGFloat, _ y: CGFloat, _ w: CGFloat, _ h: CGFloat) {
            rgb(color).setFill()
            NSBezierPath(ovalIn: NSRect(x: x - w / 2, y: y - h / 2, width: w, height: h)).fill()
        }
        let ink: UInt32 = 0x101523, black: UInt32 = 0x292d3d, white: UInt32 = 0xf7f5ea, gold: UInt32 = 0xffcf66
        let slate: UInt32 = 0x63778b, ice: UInt32 = 0xcce7ed, sand: UInt32 = 0xeac38b, grey: UInt32 = 0x9cabb6
        func eye(_ x: CGFloat, _ y: CGFloat, _ rim: UInt32 = white) {
            oval(rim, x, y, 3.4, 3.4)
            oval(ink, x, y, 2, 2)
        }
        func wake() {
            paint(0x84c5db, [3,21], [11,19,23,23,33,20], stroke: 1.5)
            paint(0x5382a6, [12,24,24,24], stroke: 1)
        }
        func swimmer(_ back: UInt32, _ head: UInt32) {
            paint(back, [6,21,8,9], [11,4,14,13,17,13], [23,11,28,16,34,14], [30,21,22,22,6,21])
            oval(head, 10, 10, 10, 10)
        }
        // The back and belly meet at the base of the tail. Move the fork aft for a squarer tail.
        func fish(_ back: UInt32, _ depth: CGFloat, _ fin: UInt32, fork: CGFloat, belly: UInt32 = ice) {
            let top = 14 - depth, bottom = 14 + depth
            paint(fin, [26,13,35,6,fork,14,35,22,26,15])
            paint(fin, [10,bottom-2,13,bottom+2,14,bottom-2,19,bottom-3,23,bottom,24,16])
            paint(back, [1,14], [depth >= 9 ? 3 : 8,top-4,17,top,28,12.5], [29,16,15,bottom+5,1,14])
            paint(belly, [1,14], [10,16,21,14,28,14], [17,bottom+2,8,bottom+2,1,14])
            paint(fin, [9,14,16,16,11,18])
            paint(slate, [7,11], [9,13,9,16,7,17], stroke: 0.8)
            eye(5, 12, gold)
        }
        switch name {
        case "gannet":
            paint(white, [1,15,9,12,19,12,31,17,35,21,23,19], [17,20,10,18,8,16])
            paint(white, [13,14,17,5,32,1,22,8,20,16])
            paint(0x454b5b, [22,4,33,0,26,6,21,9])
            paint(grey, [22,4,33,0], stroke: 0.8)
            paint(0xe2ebf0, [14,14,22,16,33,27,19,21])
            paint(0x454b5b, [25,19,34,27,25,24,22,21])
            paint(grey, [25,24,34,27], stroke: 0.8)
            oval(0xf3cc7f, 9, 13.5, 7, 6)
            paint(grey, [0,15,6,12,7,15])
            eye(8, 13, 0x9edce9)
        case "loon":
            swimmer(0x796e68, 0x978b80)
            paint(white, [5,11,9,12,12,17,15,19,28,20,28,21,6,21])
            paint(ice, [0,11,7,9,7,12])
            paint(0x554f50, [13,16], [19,10,26,15,32,15], [24,18,19,19,13,16])
            eye(9, 9)
            wake()
        case "scoter":
            swimmer(0x687185, 0x53586c)
            paint(0x353b4e, [8,20], [13,10,22,15,32,15], [29,21,16,22,8,20])
            paint(white, [11,5,14,7,15,11,12,10])
            paint(white, [5,8,7,6,8,8,6,10])
            paint(0xff842c, [1,14,2,10,5,9,7,10,8,14,5,16,1,16])
            oval(gold, 4, 11, 4, 4)
            oval(ink, 6, 13, 2.5, 2.5)
            eye(10, 10)
            wake()
        case "pelican":
            paint(0xb09c8e, [13,19], [15,15,22,15,17,10], [12,6,22,2,23,10], [23,15,30,15,36,19], [31,24,13,27,13,19])
            paint(0x756761, [18,18], [23,12,30,16,36,21], [27,20,22,24,18,18])
            paint(white, [16,10], [12,2,24,1,23,10], [21,15,19,12,17,11])
            paint(sand, [16,7], [17,3,21,3,23,7])
            paint(0xd28b57, [1,18,15,9,18,11], [18,24,10,24,1,18])
            paint(0xffdb91, [0,19,15,8,18,9,2,19])
            eye(18, 8)
        case "osprey":
            for side in [-1, 1] as [CGFloat] {
                NSGraphicsContext.saveGraphicsState()
                let mirror = NSAffineTransform()
                mirror.translateX(by: 18, yBy: 0)
                mirror.scaleX(by: side, yBy: 1)
                mirror.concat()
                paint(white, [1,11], [5,7,8,4,10,4], [13,6,15,10,18,11], [18,17], [15,15,12,11,9,11], [6,12,3,15,0,18])
                paint(0x6e5b50, [1,11], [0,18], [4,15], [6,9])  // the dark hand
                paint(0x6e5b50, [6,7.5], [10,3.5], [12,6.5], [9,8.5])  // the wrist patch
                paint(0x9b8879, [4,13.5,8,10,11,11,17,16], stroke: 1.3)
                NSGraphicsContext.restoreGraphicsState()
            }
            paint(0x9b8879, [16,17], [14,26], [22,26], [20,17])
            for y in [21.5, 24.5] as [CGFloat] { paint(0x514541, [15.5,y,20.5,y], stroke: 1) }
            oval(white, 18, 14, 5.4, 12)
            oval(white, 18, 7.5, 5.6, 5.6)
            paint(0x3a302d, [15,7.5,21,7.5], stroke: 1.6)  // the eye stripe
            paint(gold, [17,5], [18,2.5], [19,5])
            paint(0x8fb4c8, [18,15], [21.5,18,21.5,23,18,26], [14.5,23,14.5,18,18,15])  // its catch, carried head first
            paint(0x8fb4c8, [18,25], [21.5,29], [14.5,29])
            paint(0x1b1d28, [17.2,17.5,17.3,17.6], stroke: 1.5)
            for x in [15,21] as [CGFloat] { paint(0x6e5b50, [x,19,x+(18-x)*0.5,20], stroke: 1.4) }
        case "laughinggull", "ringbill":
            let laughing = name == "laughinggull"
            let summer = (4...9).contains(Calendar.current.component(.month, from: Date()))
            let hood = laughing && summer  // in winter the black hood is a gray smudge and the bill blackish
            let bill: UInt32 = !laughing ? gold : hood ? 0xee4340 : 0x4a3a40
            for x in [17,22] as [CGFloat] { paint(laughing ? 0x6a4a4a : gold, [x,18,x,26,x-4,26], stroke: 1.5) }
            paint(white, [8,10], [7,1,18,0,19,9], [20,12,28,13,35,15], [25,23,8,24,8,10])
            paint(laughing ? slate : grey, [14,14], [18,8,25,13,34,12], [30,17,18,20,14,14])
            paint(black, [24,13,35,11,32,14,35,15,26,17])
            if hood {
                paint(black, [7,9], [7,0,19,0,19,9], [16,13,9,15,7,9])
                paint(white, [10,5,13,4.5], stroke: 1)
            } else {
                oval(white, 13, 8, 11, 11)
                if laughing { oval(grey, 15.5, 6.5, 5, 4) }
            }
            paint(bill, [9,6.5], [5,7,1.5,7.5,1,10], [1.2,11.2,2.4,11,2.6,10], [5,9.8,7,10.3,9,10.8])
            if !laughing { paint(black, [3.6,7.6,5.2,7.2,5.4,9.9,3.8,10]) }
            eye(11, 7.5, hood ? white : gold)
        case "cormorant":
            paint(grey, [1,5,10,9,18,12,26,9,35,5], stroke: 1.6)
            paint(slate, [15,13,15,5], [14,0,21,1,21,6], [21,13], stroke: 2)
            paint(black, [0,5,10,9,18,12,26,9,36,5,34,13,32,11,31,16,29,14,27,18,21,16,
                          22,26,14,26,15,16,9,18,7,14,5,16,4,11,2,13])
            for side in [-1,1] as [CGFloat] {
                paint(slate, [18,13,18+side*9,11,18+side*14,8], stroke: 1.6)
                let x = 18+side*3
                paint(sand, [x,21,x+side,24,x+side*4,24], stroke: 1.2)
            }
            oval(0x394457, 18, 15, 9, 13)
            paint(black, [15,16,15,5,20,4,21,16])
            oval(black, 17, 5, 8, 7)
            paint(sand, [7,6,8,4,14,4,14,6,9,6,8,8])
            paint(0xff892b, [12,6,17,5,16,10,14,9])
            eye(16, 4, 0x78dbcf)
        case "royaltern":
            paint(white, [11,11], [11,1,24,1,24,10], [23,14,30,15,36,20], [18,27,11,22,11,11])
            paint(0xb5c5cf, [20,17], [23,11,30,16,36,20], [29,19,25,23,20,17])
            paint(black, [11,9], [12,2,21,1,29,6], [24,6,30,10,25,9,28,13,20,10])
            paint(0xff8520, [0,13,10,8,14,9,12,12,2,14])
            eye(15, 9)
        case "turnstone":
            paint(0xff892b, [16,18,13,25,9,25], stroke: 2)
            paint(0xff892b, [20,18,23,25,19,25], stroke: 2)
            paint(white, [5,11], [5,4,13,3,16,10], [20,11,24,10,34,13], [27,22,11,25,5,11])
            paint(black, [5,10,9,9,12,12,16,9,20,12,14,20,8,17])
            paint(black, [6,8], [7,4,14,4,16,10], [11,7,10,8,6,8])
            paint(black, [16,14], [21,8,26,11,34,13], [28,16,22,19,16,14])
            paint(0xc46836, [16,13,21,10,27,12,23,16])
            paint(white, [25,12,28,12,26,16,23,16])
            paint(slate, [0,12,6,9,7,12])
            paint(ink, [0,12,6,10,7,12])
            eye(9, 9)
        case "oystercatcher":
            for x in [21,25] as [CGFloat] { paint(0xf5a7a8, [x,17,x-1,26,x-4,26], stroke: 1.6) }
            paint(white, [14,13,33,13], [29,23,16,23,14,13])
            paint(slate, [11,9], [11,2,21,1,22,9], stroke: 1.6)
            paint(black, [11,9], [11,2,21,1,22,9], [25,11,30,10,36,14], [27,15,20,10,18,19], [12,17,11,12,11,9])
            paint(0x544d4d, [19,13], [23,8,28,10,35,14], [27,14,24,18,19,13])
            paint(0xff5024, [0,11,12,7,14,10,0,13])
            eye(15, 8, 0xff6729)
            oval(gold, 15, 8, 1.6, 1.6)
        case "skimmer":
            paint(white, [10,15], [11,7,17,9,20,11], [25,13,30,10,36,12], [28,16,18,19,10,15])
            paint(black, [10,13], [11,6,16,9,20,10], [26,10,31,12,36,10], [27,15,20,10,10,13])
            paint(slate, [17,11,22,2,35,0,26,5,23,12])
            paint(black, [18,14,24,13,34,20,24,18])
            paint(0xff5426, [12,11,14,14,7,20,5,16])
            paint(slate, [2,17,6,15,9,17,1,24,5,18])
            paint(ink, [2,17,6,15,9,17,2,23,6,17])
            eye(14, 11)
            paint(0x84c5db, [1,23], [9,25,20,21,34,23], stroke: 1.5)
            paint(ice, [2,23,7,21], stroke: 1)
        case "egret":
            for x in [23,27] as [CGFloat] {
                paint(grey, [x,17,x-1,27,x-4,27], stroke: 1.9)
                paint(ink, [x,17,x-1,27,x-4,27], stroke: 1.1)
            }
            paint(white, [17,17], [9,11,24,10,14,5], stroke: 4)
            oval(white, 12, 4, 8, 6)
            paint(gold, [0,5,9,3,9,6])
            eye(11, 4, gold)
            paint(white, [13,14], [15,12,23,10,34,17], [24,21,14,22,13,14])
            paint(ice, [19,14], [25,11,29,15,35,18], [28,16,25,20,19,14])
        case "sanderling", "willet":
            let raised = name == "willet", x: CGFloat = raised ? 14 : 10
            if raised {
                paint(grey, [18,17,15,26,12,26], stroke: 1.3)
                paint(grey, [21,17,24,26,21,26], stroke: 1.3)
            } else {
                for leg in [[16,17,11,25,7,25], [19,17,24,22,31,20]] as [[CGFloat]] {
                    paint(grey, leg, stroke: 1.9)
                    paint(ink, leg, stroke: 1.1)
                }
            }
            paint(raised ? 0xbab6ae : white, [x-5,11], [x-6,4,x+4,4,x+5,10], [x+9,12,23,11,33,11],
                  [26,20,13,25,x-5,11])
            paint(grey, [x-5,10], [x-5,4,x+3,4,x+5,10])
            paint(0x72788c, [0,11,x-4,8,x-4,11])
            paint(ink, [0,11,x-4,9,x-4,11])
            eye(x-1, 9)
            if raised {
                paint(0xaaa397, [15,15,21,3,34,1,33,10,24,17])
                paint(black, [19,13,26,2,34,1,33,11,25,17])
                paint(white, [21,14,28,2,31,2,25,16])
            } else {
                paint(0xb3b5b7, [13,13], [18,9,23,13,33,11], [23,19,17,18,13,13])
                paint(black, [24,13,33,11,25,16])
                paint(0x646976, [12,11,16,12,15,14,12,14])
            }
        case "dolphin":
            paint(0x83b3c9, [1,13,5,11], [6,5,11,4,16,5], [18,2,21,1,24,1],
                  [21,4,21,6,23,8], [29,12,27,20,30,21], [34,20,35,23,36,25,30,24,26,27,27,22],
                  [22,13,16,10,8,15], [2,15,1,14,1,13])
            paint(ice, [2,14], [10,12,19,5,26,19], [18,11,13,14,8,15])
            paint(slate, [12,12], [16,13,17,18,22,18], [17,21,12,18,12,12])
            eye(8, 10)
        case "rightwhale":
            paint(0x748499, [1,19], [3,6,16,10,21,13], [27,17,30,14,34,10], [34,15,31,17,35,20],
                  [31,18,29,17,26,20], [19,25,3,25,1,19])
            paint(black, [2,19], [4,8,16,11,21,14], [27,18,30,15,32,14], [30,18,25,22,17,22],
                  [13,27,11,26,10,22], [5,23,2,21,2,19])
            paint(ice, [2,20], [6,12,8,14,13,20], stroke: 1.3)
            for (x, y) in [(4,14), (6,12), (8,12), (11,11), (12,12)] {
                oval(white, CGFloat(x), CGFloat(y), 2.6, 2.4)
            }
            eye(15, 17)
            paint(ice, [13,10], [12,6,8,6,7,2], [11,2,13,5,13,10])
            paint(ice, [14,10], [14,5,17,2,21,1], [20,6,16,5,14,10])
        case "humpback":
            paint(slate, [1,14], [3,8,12,8,16,9], [21,6,21,9,24,5], [22,11,27,16,30,11],
                  [29,7,32,5,35,4,33,11,35,15,29,14], [17,21,4,21,1,14])
            paint(grey, [1,14], [10,17,16,14,27,14], [17,21,5,21,1,14])
            for x in [3,6,9,12] as [CGFloat] { oval(ice, x, x == 3 ? 12 : 10, 2.4, 2.4) }
            paint(black, [2,14,10,15], stroke: 1)
            eye(10, 13)
            paint(white, [11,16], [15,14,21,23,29,25], [22,28,13,22,11,16])
        case "seal":
            oval(0xa59382, 18, 14, 19, 19)
            paint(0xa59382, [9,13,7,21,29,21,27,13])
            eye(13, 12)
            eye(23, 12)
            oval(sand, 15, 17, 9, 7)
            oval(sand, 21, 17, 9, 7)
            paint(black, [14,14,22,14], [20,19,16,19,14,14])
            for i in [0,3] as [CGFloat] {
                paint(white, [12,16+i,3,14+i*2], stroke: 1)
                paint(white, [24,16+i,33,14+i*2], stroke: 1)
            }
            wake()
        case "shellbed":
            paint(0xf19c78, [7,24,8,20], [0,15,-2,8,5,7], [6,3,10,3,12,5], [15,2,18,4,19,6],
                  [25,7,23,14,16,20], [17,24])
            for x in [3,7,12,17,21] as [CGFloat] { paint(0xffdfad, [12,22,x,x == 12 ? 6 : 9], stroke: 1.5) }
            paint(0xb09d91, [19,11], [23,5,25,10,28,8], [35,5,35,10,35,13], [32,11,28,25,22,13])
            paint(0x494655, [20,12,34,11,28,26])
            paint(0x88716a, [20,12,24,12,28,26])
            paint(0xc2a18d, [20,12,28,26,34,11], stroke: 0.7)
        case "coquina":
            for side in [-1,1] as [CGFloat] {
                NSGraphicsContext.saveGraphicsState()
                let mirror = NSAffineTransform()
                mirror.translateX(by: 18, yBy: 0)
                mirror.scaleX(by: side, yBy: 1)
                mirror.concat()
                paint(side < 0 ? 0xffc372 : 0xd6a0da, [1,12], [6,2,14,2,17,9], [18,15,9,22,1,23])
                paint(white, [1,21], [7,20,14,14,17,10], stroke: 1.5)
                paint(white, [1,18], [6,16,11,11,14,6], stroke: 1.5)
                paint(white, [1,15,10,5], stroke: 1.5)
                paint(0x975c6b, [1,13,8,6,1,18])
                NSGraphicsContext.restoreGraphicsState()
            }
        case "sharktooth":
            paint(0x483f44, [6,8,17,4,30,9], [23,13,22,21,18,27], [15,22,13,13,6,8])
            paint(ink, [10,9,26,9,18,27])
            paint(grey, [9,10,18,26,26,10], stroke: 1.2)
            paint(ice, [12,11,16,12,18,22])
            paint(sand, [4,12], [3,1,8,0,17,5], [26,0,32,2,32,12], [26,12,21,8,17,9], [11,9,9,13,4,12])
            paint(0xb68866, [6,10], [11,7,17,9,17,5], [18,8,25,6,30,10], stroke: 1.3)
        case "whelk":
            paint(sand, [4,11,2,7,7,7,7,3,11,5,15,0,18,5,24,3,23,8,28,10,25,13],
                  [24,19,29,23,35,26], [19,24,13,21,6,18])
            paint(0xb87247, [6,16], [12,18,14,6,23,10], [14,4,11,15,6,12])
            paint(0xffe1b0, [5,10], [10,12,13,3,22,7], [13,0,11,10,5,10])
            paint(0x914c39, [10,18], [17,13,22,7,24,15], [23,21,29,23,35,26], [20,21,18,16,10,18])
            paint(0xffad72, [12,18], [21,13,21,11,22,16], [22,19,18,15,12,18])
        case "sanddollar":
            oval(0xc5a886, 18, 14, 27, 27)
            oval(0xffedca, 18, 13, 26, 25)
            for i in 0..<5 {
                NSGraphicsContext.saveGraphicsState()
                let turn = NSAffineTransform()
                turn.translateX(by: 18, yBy: 13)
                turn.rotate(byDegrees: CGFloat(i)*72)
                turn.concat()
                paint(0xa67159, [0,0], [-5,-5,-2,-9,0,-10], [2,-9,5,-5,0,0])
                paint(0x5d4334, [-0.8,-5], [-0.8,-10.5,0.8,-10.5,0.8,-5])  // the keyhole sand dollar's slots
                NSGraphicsContext.restoreGraphicsState()
            }
            oval(white, 18, 13, 3, 3)
        case "seastar":
            paint(0xf08048, [1,10,13,9,18,0,22,9,35,10,25,17,29,27,18,21,7,27,11,16])
            for (x,y) in [(18,5),(18,9),(18,13),(7,12),(12,13),(24,13),(29,12),(14,17),(11,22),(22,17),(25,22)] {
                oval(0xffd49c, CGFloat(x), CGFloat(y), 2.4, 2.4)
            }
            oval(0xc25036, 18, 17, 3, 3)
        case "eggcase":
            for x in [4,15] as [CGFloat] {
                let d: CGFloat = x == 4 ? -2 : 2
                paint(grey, [x,9], [x+d*2,1,x-d,0,x-d,4], stroke: 1.5)
                paint(grey, [x,19], [x+d*2,27,x-d,28,x-d,24], stroke: 1.5)
            }
            paint(black, [3,7], [9,10,11,10,16,7], [14,14,14,14,16,21], [10,19,9,19,3,21], [5,14,5,14,3,7])
            paint(grey, [3,7], [9,10,11,10,16,7], [14,14,14,14,16,21], [10,19,9,19,3,21], [5,14,5,14,3,7], stroke: 1)
            paint(0x545465, [7,11,7,17], stroke: 1.4)
            for i in 0..<9 {
                let x = CGFloat([26,23,24,28,31,30,26,23,24][i]), y = CGFloat(i) * 2.5 + 4
                oval(0xab7447, x, y+1, 9, 4)
                oval(sand, x, y, 9, 3)
            }
        case "seaturtle":
            paint(0xc88557, [12,16], [8,20,14,25,16,27], [18,22,16,18,12,16])
            paint(0xbf7148, [25,15,35,12,32,18,36,23,28,20])
            paint(sand, [4,14,15,9,32,17], [28,22,10,22,4,14])
            paint(0xa35338, [8,15], [13,2,26,1,33,17], [23,19,16,18,8,15])
            paint(0xf2b878, [9,14,17,11,22,12,26,16,32,17], stroke: 1.2)
            paint(sand, [17,11,19,6,24,8,22,12], stroke: 1)
            oval(0xe58d58, 7, 12, 13, 11)
            paint(sand, [1,14,9,15,5,18,1,17])
            eye(5, 11)
            paint(0xe3915d, [12,16], [20,13,20,21,29,26], [19,27,14,22,12,16])
            for x in [14,17,20] as [CGFloat] { oval(0x9c5035, x, x+2, 2, 2) }
        case "turtletracks":  // a loggerhead's flippers alternate, left then right, with no tail line between them
            for (i, y) in ([1, 6, 11, 16, 21] as [CGFloat]).enumerated() {
                let x: CGFloat = i % 2 == 0 ? 11 : 25, side: CGFloat = i % 2 == 0 ? -1 : 1
                paint(sand, [x-side*3,y+1], [x+side*4,y-1,x+side*9,y+1,x+side*8,y+6], [x+side*4,y+3,x,y+4,x-side*3,y+4])
                paint(0xa47b55, [x-side*5,y+3,x-side*4,y+6], stroke: 1.2)
            }
        case "jelly":
            for x in stride(from: CGFloat(6), through: 30, by: 3) {
                paint(0xb8adf3, [x,16], [x-3,20,x+2,21,x-1,24], stroke: 1.2)
            }
            paint(0x8986d5, [3,17], [3,-2,33,-2,33,17], [27,22,9,22,3,17])
            paint(ice, [3,17], [10,19,26,19,33,17], stroke: 1.4)
            for x in [14,22] as [CGFloat] {
                for y in [8,14] as [CGFloat] {
                    oval(0xffdef1, x, y, 6.6, 5.8)
                    oval(0x8986d5, x, y, 3.5, 2.8)
                }
            }
        case "manowar":
            for i in [0,1,2,3] as [CGFloat] {
                let x = 8+i*4
                paint(i == 1 ? 0xd297ff : 0x778bfc, [x,11], [x-7,20,x+9,14,x+5,21],
                      [x+2,27,x+9,20,x+12,26-i], stroke: 1.3)
            }
            paint(0x8b73f0, [2,12], [6,4,13,7,18,2], [23,5,26,2,33,12], [30,17,7,17,2,12])
            paint(0x7ed7ff, [2,12], [13,6,25,13,33,12], [29,18,8,18,2,12])
            paint(0xf4afff, [6,8,13,6,18,2,25,5,29,8], stroke: 1.5)
            oval(ice, 11, 11, 8, 2)
        case "combjelly":
            oval(0x96cada, 18, 14, 21, 26)
            oval(0x455b78, 18, 14, 19, 24)
            let colors: [UInt32] = [0xff8ab4, gold, 0x79f5c6, 0x69caff, 0xdba1ff]
            for side in [-1,1] as [CGFloat] {
                for (i,offset) in [4,7,8,8,7].enumerated() {
                    let y = 4+CGFloat(i)*4
                    let x = 18+side*CGFloat(offset)
                    paint(colors[i], [x,y,x+side*(2-CGFloat(i)),y+3], stroke: 1.6)
                    paint(colors[i], [18+side*3,y,18+side*3,y+3], stroke: 1.6)
                }
            }
        case "monarch":
            for side in [-1,1] as [CGFloat] {
                NSGraphicsContext.saveGraphicsState()
                let mirror = NSAffineTransform()
                mirror.translateX(by: 18, yBy: 0)
                mirror.scaleX(by: side, yBy: 1)
                mirror.concat()
                paint(ink, [0,15], [-8,10,-1,27,-13,25], [-19,23,-15,17,-13,14], [-17,10,-21,-2,-12,1],
                      [-6,3,-3,9,0,15])
                paint(0xff8625, [-1,14], [-7,6,-11,4,-14,5], [-13,14,-9,13,-1,14])
                paint(0xff9a30, [-2,15], [-11,13,-14,18,-12,21], [-8,25,-4,20,-2,15])
                paint(ink, [-3,14,-10,10,-14,10], stroke: 1.2)
                paint(ink, [-10,10,-9,6], stroke: 1)
                paint(ink, [-3,15,-12,19], stroke: 1.2)
                paint(ink, [-7,17,-7,22], stroke: 1)
                for (x,y) in [(-14,3),(-16,6),(-15,10),(-14,17),(-14,21),(-11,24),(-7,23)] {
                    oval(white, CGFloat(x), CGFloat(y), 1.6, 1.6)
                }
                paint(grey, [0,10,-3,5], stroke: 1)
                NSGraphicsContext.restoreGraphicsState()
            }
            oval(black, 18, 15, 3.5, 15)
        case "horseshoe":
            paint(sand, [20,15,36,26,19,18])
            paint(0x967451, [11,16,23,7,23,11,27,10,26,14,29,14,25,17,26,20,22,20,21,23,18,21,17,24,14,21])
            paint(0xb58d61, [10,25], [0,22,0,11,6,6], [11,1,20,2,26,4], [19,9,12,16,10,25])
            paint(sand, [5,20], [1,10,11,3,20,5], stroke: 1.6)
            paint(0x77563e, [6,11,16,16,13,9])
            oval(black, 8, 16, 2, 3)
            oval(black, 14, 7, 3, 2)
        case "fiddler":
            for i in [0,1,2] as [CGFloat] {
                paint(0xc58363, [21,16+i*2,14-i,17+i*2,11-i,22+i*2], stroke: 1.7)
                paint(0xc58363, [28,16+i*2,34-i,16+i*2,35-i,21+i*2], stroke: 1.7)
            }
            for x in [21,27] as [CGFloat] {
                paint(sand, [x,15,x,9], stroke: 2)
                eye(x, 9)
            }
            paint(0xa46653, [16,13,32,13,29,21,19,21])
            paint(sand, [18,14,30,14,27,17,21,17])
            paint(0xf39851, [19,18], [5,24,-3,11,3,2], [6,10,9,10,15,4], [16,9,10,14,6,12], [8,17,15,15,19,18])
            paint(0xffe4b7, [3,2], [6,10,10,9,15,4], [14,12,1,16,3,2])
            paint(sand, [29,15,31,9,33,12,35,9,35,14])
        case "ghostcrab":
            for side in [-1,1] as [CGFloat] {
                for i in [0,1,2] as [CGFloat] {
                    paint(0xe2aa6c, [18+side*7,16+i*2,18+side*(15-i*2),15+i*3,18+side*(17-i*2),20+i*3], stroke: 1.7)
                }
                let x = 18 + side*5
                paint(sand, [x,13,x,6], stroke: 3)
                oval(gold, x, 5, 5, 6)
                oval(ink, x, 4, 3.5, 4)
            }
            paint(sand, [8,11,28,11,26,21,10,21])
            paint(0xffebbd, [9,12,27,12,23,16,13,16])
            paint(0xf4b965, [11,16], [2,18,0,10,2,3], [5,9,6,9,9,5], [11,9,7,12,11,16])
            paint(gold, [26,15], [30,9,26,10,29,6], [31,11,32,9,34,6], [35,13,31,15,26,15])
        case "molecrab":
            for side in [-1,1] as [CGFloat] {
                paint(sand, [18+side*3,11], [18+side*5,6,18+side*10,5,18+side*14,3], stroke: 1)
                for i in [0,1,2,3] as [CGFloat] {
                    let x = 18+side*(6+i*2)
                    paint(sand, [x,7-i,x+side,3-i], stroke: 1)
                    paint(sand, [x,7-i,x+side*4,8-i], stroke: 1)
                }
                for y in [14,17,20] as [CGFloat] { paint(sand, [18+side*6,y,18+side*10,y+3], stroke: 1.5) }
            }
            oval(0xb6a38e, 18, 17, 17, 20)
            oval(0xd9c8af, 18, 15, 16, 15)
            for y in [16,20,23] as [CGFloat] { paint(0x867766, [11,y], [14,y+2,22,y+2,25,y], stroke: 1) }
            eye(14, 9)
            eye(22, 9)
        case "ray":
            paint(sand, [18,14], [22,19,14,22,22,27], stroke: 1.1)
            paint(0x87603f, [1,10,12,4], [14,0,16,1,18,5], [20,1,22,0,24,4], [35,10],
                  [28,10,24,16,18,16], [12,16,8,10,1,10])
            paint(0xa87c56, [1,10,12,4,9,10,14,15])
            paint(0xa87c56, [35,10,24,4,27,10,22,15])
            oval(ink, 13, 6, 2, 2)
            oval(ink, 23, 6, 2, 2)
        case "shark":
            paint(grey, [6,20], [10,18,11,6,27,2], [22,9,21,16,29,21])
            paint(ink, [15,9], [17,6,22,3,27,2], [25,5,24,7,24,10])
            paint(ice, [13,12], [16,7,22,3,27,2], [24,6,23,10], stroke: 0.9)
            wake()
        case "smallshark", "dogfish":
            let spiny = name == "dogfish"
            paint(grey, [0,14], [9,5,17,11,28,13], [36,3,33,13,35,19,28,16],
                  [21,17,7,21,0,14])
            paint(white, [0,14], [11,17,20,15,28,15], [17,18,7,21,0,14])
            paint(grey, [11,11,16,3,18,11,23,13,26,8,27,14])
            paint(slate, [9,15,13,22,14,15])
            if spiny {
                paint(gold, [11,10,14,3], stroke: 1.3)
                paint(gold, [22,12,25,7], stroke: 1.3)
                for x in [10,14,18,22,25] as [CGFloat] { oval(white, x, x < 19 ? 11 : 13, 2, 2) }
            } else {
                paint(grey, [17,17,20,20,20,16,22,16,25,19,25,16])
                for x in [8,10,12] as [CGFloat] { paint(slate, [x,12,x-1,15], stroke: 1) }
            }
            eye(5, 13)
            paint(ink, [3,16,7,16], stroke: 0.8)
        case "flounder":
            paint(0xc99863, [1,14], [7,1,19,1,29,11], [35,9,35,19,29,17], [20,27,7,26,1,14])
            paint(0x896246, [1,14], [9,4,21,6,30,14], [20,22,8,23,1,14])
            for i in 0..<34 {  // fine mottling, as the summer and southern flounders here have
                let x = 9 + CGFloat((i * 13) % 19), y = 8 + CGFloat((i * 7) % 13)
                oval(i % 3 == 0 ? sand : 0x5d4334, x, y, 1.6, 1.4)
            }
            eye(7, 12)
            eye(7, 16)
        case "whiting":
            paint(slate, [9,11,14,1,16,9,18,5,26,11])
            fish(0x9baab1, 5, grey, fork: 35)
            paint(white, [3,16,3,21], stroke: 1.4)
            paint(ice, [9,10,14,1], stroke: 1.1)
        case "weakfish":
            paint(slate, [9,10,14,2,16,9,19,6,26,12])
            paint(gold, [17,17,21,23,25,16])
            fish(0xa899b7, 7, gold, fork: 33)
            for x in [9,13,17,21] as [CGFloat] {
                oval(ink, x, 9, 2.3, 1.6)
                oval(ink, x+2, 12, 2.3, 1.6)
                oval(ink, x+4, 15, 2.3, 1.6)
            }
            paint(gold, [8,14,15,17,10,19])
        case "stingray":
            paint(sand, [17,15], [21,23,32,16,35,27], stroke: 1.4)
            paint(0x9e907e, [1,16,11,2,26,6,18,19])
            paint(sand, [1,16,11,2,10,11,18,19])
            paint(0x73685d, [11,2,10,11,22,18,17,9])
            paint(sand, [10,8,19,16], stroke: 1.4)
            eye(9, 7, sand)
            eye(15, 5, sand)
        case "mullet":
            paint(grey, [10,6,16,0,15,7])
            paint(grey, [20,10,26,6,24,13])
            paint(grey, [24,16,35,14,29,20,29,27,22,19])
            paint(0xa7bcc7, [2,8], [1,0,17,1,26,17], [25,23,1,15,2,8])
            paint(white, [2,8], [4,12,19,11,26,19], [18,18,3,16,2,8])
            for y in [6,8.5] as [CGFloat] { paint(slate, [10,y], [17,y+1,20,y+6,24,y+8], stroke: 1) }
            paint(slate, [9,10,13,16,14,11])
            eye(6, 7)
            paint(ice, [20,23,16,20], stroke: 1.4)
            paint(0x84c5db, [7,25], [12,23,18,27,26,25], stroke: 1.5)
        case "puffer":
            paint(gold, [23,14,35,8,33,14,35,20,23,16])
            paint(0xb99656, [16,6,22,1,23,9])
            oval(0xd1b26d, 16, 14, 25, 23)
            paint(white, [4,14], [12,18,21,13,28,16], [25,28,7,30,4,14])
            paint(white, [6,12,1,11,3,14,1,16,6,16])
            paint(ink, [2,14,5,14], stroke: 1)
            for (x,y) in [(14,6),(19,9),(24,12),(13,13),(17,21),(22,19),(10,18)] {
                oval(0x624837, CGFloat(x), CGFloat(y), 3, 3)
            }
            paint(gold, [16,14,22,12,21,17])
            eye(8, 10)
        case "blackdrum":
            paint(grey, [7,10,11,2,15,6,18,3,27,12])
            fish(0xa8b0b0, 9, grey, fork: 34)
            for (x,h) in [(8,7),(13,8),(18,6),(23,4)] as [(CGFloat, CGFloat)] {
                paint(black, [x,14-h,x+1,14+h], stroke: 2.7)
            }
            for x in [3,5,7] as [CGFloat] { paint(white, [x,18.5,x-0.5,21], stroke: 1) }
        case "reddrum":
            paint(0xc67d56, [9,10,14,3,16,8,20,5,27,12])
            fish(0xd38051, 7, 0xc96844, fork: 34, belly: 0xffd6a1)
            oval(white, 26, 13, 6, 6)
            oval(ink, 26, 13, 4.6, 4.6)
        case "speckledtrout":
            paint(grey, [10,11,15,4,16,9,19,6,26,11])
            fish(0x92abae, 5.5, 0x9cb0bd, fork: 34)
            for (x,y) in [(10,10),(14,8),(18,9),(22,10),(26,12),(12,13),(16,12),(20,13),(23,14),(33,10),(32,14),(34,17)] {
                oval(ink, CGFloat(x), CGFloat(y), 2, 2)
            }
            paint(gold, [1,14,8,16,2,17])
        case "bluefish":
            paint(0x6d9ca9, [10,10,15,4,16,9,20,5,26,12])
            fish(0x3f9396, 6, 0x68a8b8, fork: 30)
            paint(ink, [0,14,11,16,0,20])
            paint(white, [1,14,9,15,8,17,6,15,4.5,17.5,3,15,2,17])
            paint(ice, [1,20,10,16], stroke: 1.5)
        case "spot", "croaker":
            let spot = name == "spot"
            paint(0xb5976a, [8,10,14,3,16,8,19,5,26,12])
            fish(spot ? 0xc9b277 : 0xb6987b, spot ? 7 : 6, 0xc4a474, fork: spot ? 32 : 35)
            for x in [12,15,18,21] as [CGFloat] {
                if spot { paint(0x836d57, [x,9,x+4,16], stroke: 1) }
                else { paint(0x705244, [x,9], [x+4,11,x,13,x+4,16], stroke: 1.1) }
            }
            if spot { oval(ink, 10, 11, 4.6, 4.6) }
            else {
                for x in [3,5,7] as [CGFloat] { paint(white, [x,17,x-1,20], stroke: 1) }
            }
        case "sheepshead":
            paint(grey, [7,9,10,2,12,5,14,1,16,5,19,2,20,6,23,4,26,12])
            fish(0xc6cacc, 10, slate, fork: 33)
            for (x,h) in [(8,8),(12.5,9),(17,8),(21.5,6),(26,2)] as [(CGFloat, CGFloat)] {
                paint(black, [x,14-h,x,14+h], stroke: 2.7)
            }
            paint(ink, [0,14,7,15,5,19,0,19])
            paint(white, [1,14,3,14,3,17,1,17])
            paint(white, [3.7,14,6,15,6,17,3.7,17])
            paint(ice, [1,19,6,19], stroke: 1.3)
        case "spanish", "kingmackerel":
            let king = name == "kingmackerel"
            paint(king ? slate : 0x41465b, [10,11,14,3,19,10])
            paint(slate, [19,11,23,6,26,12])
            fish(king ? 0x5784a8 : 0x61989b, king ? 4 : 5, grey, fork: 30)
            if king {
                paint(ink, [7,12,18,11,21,16,29,15], stroke: 1.4)
            } else {
                for x in [10,15,20,25] as [CGFloat] {
                    oval(0xffc524, x, 12, 3.4, 2.6)
                    if x < 25 { oval(0xffb31c, x+2, 15.5, 3, 2.4) }
                }
            }
        case "pompano":
            paint(gold, [12,9,22,1,21,6,26,11,24,18,23,26,16,22])
            fish(0xa3bac4, 9, gold, fork: 30, belly: 0xffde79)
            paint(white, [1,14], [8,15,17,11,27,14], [13,15,4,20,1,14])
            paint(gold, [10,15,16,17,11,18])
        default:
            return false
        }
        return true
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
        guard let glyph = glyphs[name == "leaper" ? "fish" : name] as NSString? else { return false }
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
        let alpha = alpha * min(0.05 + CGFloat(moon.lit ?? 1) / 0.08, 1)  // a new moon is all but unseen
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
        rgb(0xf5e9cf, 0.4 * alpha).setStroke()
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
        let up = scene.sun?.up ?? 20, cloud = min(max(scene.air?.cloud ?? 1, 0), 1)  // no reading: not a clear sky
        let light = ease((up + 10) / 18), dark = ease((-up - 4) / 8)
        let life = scene.life ?? [], kind = scene.air?.kind ?? "", speed = scene.wind?.speed ?? 0
        // where the wind blows, as seen: to the right (1) or the left (-1), and out to sea (1) or in from it (-1)
        let toward = scene.wind?.toward.map { CGFloat($0) * .pi / 180 }
        let across = toward.map { sin($0) } ?? 0

        // from top to bottom: the sky, the horizon, the sea, the sand, and the cut through them
        let more = max(rect.height - 424, 0)
        let horizon = y0 + 134 + more * 0.32, cut = horizon + 102 + more * 0.36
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
        let drawn = scene.air == nil ? 0 : cloud  // unknown weather is a grey sky, not drawn cloud
        for i in 0..<Int((drawn * 9).rounded()) {  // thin ones, high up
            let x = x0 + w * scatter(i, 21), y = y0 + (horizon - y0) * (0.22 + 0.6 * scatter(i, 22)), long = (50 + 90 * scatter(i, 23)) * k
            NSGradient(colors: [rgb(0xffffff, 0), rgb(0xffffff, 0.05 + 0.13 * CGFloat(light)), rgb(0xffffff, 0)])!
                .draw(in: NSBezierPath(ovalIn: NSRect(x: x - long / 2, y: y, width: long, height: 3 + 3 * scatter(i, 24))), angle: 0)
        }
        // clouds: as many as cover the sky
        let spots: [(CGFloat, CGFloat, CGFloat)] = [(0.66, 0.42, 1.2), (0.2, 0.55, 0.95), (0.42, 0.68, 0.85), (0.88, 0.62, 1.05),
                                                    (0.06, 0.78, 0.9), (0.6, 0.82, 0.75)]
        for (x, y, small) in spots.prefix(Int((drawn * 6).rounded())) {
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
        let yearly = scene.stands.map { max($0.high - $0.low, 1) } ?? 1
        func reach(_ feet: Double) -> CGFloat {
            horizon + 50 + more * 0.1 + (22 + more * 0.05) * CGFloat(min(max((feet - (scene.stands?.low ?? 0)) / yearly, 0), 1))
        }
        let water = scene.stands.map { reach($0.height) } ?? horizon + 62 + more * 0.12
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
        for i in 0..<(height > 0 ? min(1 + Int(height), 4) : 0) {  // breakers: more and higher ones in a higher sea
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
        let warm = rgb(0xffe0a0), pale = rgb(0xdfe3f5)
        func sun(_ p: NSPoint) {
            if scene.air == nil {  // the sky is not known (it may be a storm): where the sun is, and no sunshine
                warm.setStroke()
                let ring = NSBezierPath(ovalIn: NSRect(x: p.x - 4, y: p.y - 4, width: 8, height: 8))
                ring.setLineDash([2, 2], count: 2, phase: 0)  // dashed: not the ring of a sun below the horizon
                ring.stroke()
                return
            }
            let color = mix(0xffb27a, 0xffe9a8, up / 18), bright = CGFloat(1 - cloud * 0.4)
            NSGradient(starting: color.withAlphaComponent(0.5 * bright), ending: color.withAlphaComponent(0))!
                .draw(fromCenter: p, radius: 0, toCenter: p, radius: 38 * k, options: [])
            color.withAlphaComponent(bright).setFill()
            NSBezierPath(ovalIn: NSRect(x: p.x - 9 * k, y: p.y - 9 * k, width: 18 * k, height: 18 * k)).fill()
        }
        let bodies = [(scene.sun, warm, false), (scene.moon, pale, true)].compactMap { b in b.0.map { ($0, b.1, b.2) } }
        NSGraphicsContext.saveGraphicsState()
        NSBezierPath(rect: NSRect(x: x0, y: y0, width: w, height: horizon - y0)).addClip()
        bodies.forEach { path($0.0, $0.1) }
        var marks: [(String, NSPoint, CGFloat)] = []  // each with what it says and how much room it takes
        for (body, color, isMoon) in bodies {
            if body.below { continue }
            let behind = abs(body.bearing) > 90, side: CGFloat = body.bearing < 0 ? -1 : 1
            let said = behind && scene.shore_faces != nil  // an unknown shore has no "behind you"
            var p = place(body.bearing, body.up)
            p.x = min(max(p.x, x0 + 14), x0 + w - 14)
            p.y = min(max(p.y, y0 + 60), horizon)
            if behind {  // at the edge it is nearest to, dimmed, and said to be behind
                p.x -= side * 8
                if let other = marks.first, hypot(other.1.x - p.x, other.1.y - p.y) < 26 { p.x -= side * 28 }
            }
            faded(behind ? 0.45 : 1) {
                if isMoon { moon(body, p, 9 * k, 1) } else { sun(p) }
                if said {
                    let tip = p.x + side * 17
                    stroke([NSPoint(x: tip - side * 4, y: p.y - 5), NSPoint(x: tip, y: p.y), NSPoint(x: tip - side * 4, y: p.y + 5)], color, 1.6)
                }
            }
            marks.append(([body.text, said ? "behind you" : nil].compactMap { $0 }.joined(separator: ", "), p, 12 * k))
            if !behind, cloud < 0.75, body.up < 55 {  // its light on the water
                NSGraphicsContext.saveGraphicsState()
                NSGraphicsContext.current!.cgContext.resetClip()
                NSBezierPath(rect: NSRect(x: x0, y: horizon, width: w, height: water - horizon)).addClip()
                for i in 0..<14 {
                    let y = horizon + 2 + (water - horizon) * CGFloat(i) / 14, long = (3 + CGFloat(i) * 0.9) * (0.6 + scatter(i, 13))
                    let x = p.x + (scatter(i, 14) - 0.5) * (4 + CGFloat(i))
                    stroke([NSPoint(x: x - long, y: y), NSPoint(x: x + long, y: y)], color.withAlphaComponent((isMoon ? 0.3 * CGFloat(body.lit ?? 1) : 0.5) * CGFloat(1 - cloud)), 1.4)
                }
                NSGraphicsContext.restoreGraphicsState()
            }
        }
        NSGraphicsContext.restoreGraphicsState()
        // under the horizon there is where it will come up; the moon's phase is said there, not drawn
        for (body, color, isMoon) in bodies where body.below {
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
            let phase = isMoon ? body.lit.map { "\(Int((min(max($0, 0), 1) * 100).rounded(.toNearestOrEven)))% lit" } : nil
            let said = behind && scene.shore_faces != nil
            marks.append(([body.text, phase, said ? "behind you" : nil].compactMap { $0 }.joined(separator: ", "), p, 6))
        }
        if let faces = scene.shore_faces {  // which way it is, under the horizon
            for (i, name) in ["N", "NE", "E", "SE", "S", "SW", "W", "NW"].enumerated() {
                let bearing = (Double(i) * 45 - faces + 540).truncatingRemainder(dividingBy: 360) - 180
                guard abs(bearing) <= 86 else { continue }
                let x = place(bearing, 0).x, box = NSRect(x: x - 12, y: horizon + 4, width: 24, height: 14)
                stroke([NSPoint(x: x, y: horizon - 2), NSPoint(x: x, y: horizon + 3)], rgb(0xeff1f5, 0.7))
                label(name, box, .small, align: .center, mono: true)
                taken.append(box)
            }
        }


        // the sand, dark as far as the last high tide came while the water goes out; dashed how far it has yet to come
        let dry = mix(0x5d5566, 0xdcc49c, light).blended(withFraction: CGFloat(cloud * 0.2), of: mix(0x4a4658, 0xa89f94, light))!
        fill(under: shore(water), to: cut + 1, dry, dry.blended(withFraction: 0.18, of: rgb(0x2c2a3c))!)
        if let tide = scene.tide, let to = tide.to {
            let line = reach(to)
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
        if let wind = scene.wind {
            if let toward {
                let foot = NSPoint(x: x0 + w * 0.2, y: cut - 14), top = NSPoint(x: foot.x, y: foot.y - 62 * k)
                windsock(top, foot, toward, CGFloat(speed), k)
                if wind.bugs == true { midges(NSPoint(x: foot.x + 30 * k, y: top.y + 30 * k), k, mix(0xd9d4e8, 0x2b2620, light)) }
                // the animals keep clear of where it stands
                taken.append(NSRect(x: foot.x - 50 * k, y: top.y - 40 * k, width: 100 * k, height: foot.y - top.y + 54 * k))
            } else {  // which way it blows on this beach is not known
                note(wind.text, NSPoint(x: x0 + 50, y: ground - 10))
            }
        }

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
        if let wind = scene.wind, toward != nil {  // with no direction it is written by the sand instead
            label(wind.text, NSRect(x: x0 + pad, y: y0 + 51, width: w * 0.7, height: 16), .small)
            taken.append(NSRect(x: x0 + pad, y: y0 + 51, width: self.size(wind.text, .small).width, height: 16))
        }
        taken.append(NSRect(x: x0 + pad, y: y0 + 12, width: 170, height: 20))  // the card's title
        let wet = measure(scene, paper, { note($0, $1, right: $2) }, bold, { stroke($0, $1, $2, dash: $3) })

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
            let at = places.first(where: free) ?? places[0]
            note(text, at)
            taken.append(NSRect(x: at.x, y: at.y, width: wide, height: 15))
        }
        inhabit(life, k, dark: dark == 1, kind: kind, [
            .sky: NSRect(x: x0 + 8, y: y0 + 56, width: w - 16, height: horizon - y0 - 62),
            .sea: NSRect(x: x0 + 8, y: horizon + 17, width: w - 16, height: water - horizon - 19),
            .edge: NSRect(x: x0 + w * 0.3, y: water - 6, width: w * 0.7 - 8, height: 26),
            .sand: NSRect(x: x0 + 8, y: water + 12, width: w - 16, height: cut - water - 13),
            .finds: NSRect(x: x0 + w * 0.27, y: water + 9, width: w * 0.68, height: cut - water - 10),
            .water: wet.water,
        ], taken + wet.taken, NSRect(x: x0, y: y0, width: w, height: cut - y0), wet.bed)
        NSGraphicsContext.restoreGraphicsState()
    }

    // A windsock over a ring on the sand, seen from the beach and a little from above: it leaves the pole the way the
    // wind blows, and the mark on the ring is that way exactly (toward 0 is out to sea). The streaks ahead of its mouth
    // are where it comes from, more of them the harder it blows: under 8, 19, 32 mph and over. None in a calm.
    func windsock(_ top: NSPoint, _ foot: NSPoint, _ toward: CGFloat, _ speed: CGFloat, _ k: CGFloat) {
        let right = sin(toward), away = cos(toward), tilt: CGFloat = 0.72, long = 50 * k
        let calm = speed < 1, droop: CGFloat = calm ? 1.5 : (1 - min(speed / 15, 1)) * 0.45
        let around = NSRect(x: foot.x - 30 * k, y: foot.y - 30 * k * tilt * 0.7, width: 60 * k, height: 60 * k * tilt * 0.7)
        rgb(0x3a2a1c, 0.22).setFill()
        NSBezierPath(ovalIn: around).fill()
        let ring = NSBezierPath(ovalIn: around)
        ring.lineWidth = 1.2
        rgb(0xfff3dc, 0.75).setStroke()
        ring.stroke()
        if !calm {
            let mark = NSPoint(x: foot.x + right * around.width / 2, y: foot.y - away * around.height / 2)
            let shade = NSBezierPath(), half = NSPoint(x: away * 5 * k, y: right * 5 * k * tilt * 0.7)  // the sock's shadow
            shade.move(to: NSPoint(x: foot.x - half.x, y: foot.y - half.y))
            shade.line(to: mark)
            shade.line(to: NSPoint(x: foot.x + half.x, y: foot.y + half.y))
            shade.close()
            rgb(0x11111b, 0.5).setFill()
            shade.fill()
            rgb(0x11111b, 0.8).setFill()
            NSBezierPath(ovalIn: NSRect(x: mark.x - 4.5 * k, y: mark.y - 4.5 * k, width: 9 * k, height: 9 * k)).fill()
            rgb(0xf5793a).setFill()
            NSBezierPath(ovalIn: NSRect(x: mark.x - 3 * k, y: mark.y - 3 * k, width: 6 * k, height: 6 * k)).fill()
        }
        func stroke(_ path: NSBezierPath, _ color: NSColor, _ width: CGFloat) {
            path.lineWidth = width
            path.lineCapStyle = .round
            color.setStroke()
            path.stroke()
        }
        let pole = NSBezierPath()
        pole.move(to: foot)
        pole.line(to: top)
        stroke(pole, rgb(0x11111b, 0.55), 4 * k)
        stroke(pole, rgb(0xeff1f5), 2 * k)
        // the air coming in: level lines on the ground's plan, drawn at the sock's height
        func streaks() {
            let count = calm ? 0 : speed < 8 ? 1 : speed < 19 ? 2 : speed < 32 ? 3 : 4
            for (off, up) in [(-14, 4), (14, 4), (-24, -6), (24, -6)].prefix(count).map({ (CGFloat($0.0) * k, CGFloat($0.1) * k) }) {
                func point(_ ahead: CGFloat) -> NSPoint {
                    NSPoint(x: top.x - right * ahead + away * off, y: top.y + away * tilt * ahead + right * tilt * off - up)
                }
                let line = NSBezierPath()
                line.move(to: point(38 * k))
                line.line(to: point(15 * k))
                stroke(line, rgb(0x11111b, 0.45), 4 * k)
                stroke(line, rgb(0xf7f3ea, 0.95), 2 * k)
            }
        }
        // how far along the ground and how far down the cloth is, at a part of its length
        func reach(_ part: CGFloat) -> (CGFloat, CGFloat) {
            (0..<24).reduce((0, 0)) { sum, i in
                let at = part * (CGFloat(i) + 0.5) / 24, angle = droop * at * at
                return (sum.0 + cos(angle) * part / 24, sum.1 + sin(angle) * part / 24)
            }
        }
        func band(_ part: CGFloat, _ grow: CGFloat) -> NSBezierPath {
            let (far, down) = reach(part), size = 1 - 0.3 * away * far, r = (11 - 6.5 * part) * size * k + grow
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
        if away < 0 { streaks() }  // from out at sea: they are behind the sock
        rgb(0x11111b, 0.55).setFill()
        for step in 0...40 { band(CGFloat(step) / 40, 1.4).fill() }
        let ends = (0..<5).map { (CGFloat($0) / 5, CGFloat($0 + 1) / 5) }
        for (i, (a, b)) in away >= 0 ? Array(ends.enumerated().reversed()) : Array(ends.enumerated()) {  // the farthest first
            (i % 2 == 0 ? rgb(0xf5793a) : rgb(0xf7f3ea)).setFill()
            for step in 0...12 { band(a + (b - a) * CGFloat(step) / 12, 0).fill() }
        }
        let end = band(away >= 0 ? 0 : 1, 0)  // the end that is seen into
        rgb(0x5a2413).setFill()
        end.fill()
        stroke(end, rgb(0xf7f3ea), 1.2)
        if away >= 0 { streaks() }
    }

    // A few biting midges.
    func midges(_ center: NSPoint, _ k: CGFloat, _ color: NSColor) {
        color.setFill()
        color.setStroke()
        for (x, y) in [(0, 0), (11, -7), (15, 6)] as [(CGFloat, CGFloat)] {
            let at = NSPoint(x: center.x + x * k, y: center.y + y * k)
            NSBezierPath(ovalIn: NSRect(x: at.x - 1.8 * k, y: at.y - 1.2 * k, width: 3.6 * k, height: 2.4 * k)).fill()
            let wings = NSBezierPath()
            wings.move(to: NSPoint(x: at.x - 3.5 * k, y: at.y - 3.5 * k))
            wings.line(to: at)
            wings.line(to: NSPoint(x: at.x + 3.5 * k, y: at.y - 3.5 * k))
            wings.lineWidth = 0.9
            wings.stroke()
        }
    }

    // Where in the picture each animal is met.
    enum Habitat: CaseIterable { case sky, sea, edge, sand, finds, water }
    static let habitats: [Habitat: String] = [
        .sky: "bird osprey royaltern butterfly monarch",
        .sea: "gannet skimmer loon scoter pelican whale rightwhale humpback dolphin shark turtle seaturtle mullet leaper",
        .edge: "sanderling willet oystercatcher turnstone molecrab coquina",
        .sand: "seal laughinggull ringbill cormorant crab ghostcrab horseshoe turtletracks manowar",
        .finds: "shell shellbed eggcase sharktooth whelk sanddollar seastar",  // lying on the sand
    ]  // every other one is under water: the fish, the rays and the jellies

    // listed, not drawn: marsh animals, and the sparkle that stands for anything without a drawing of its own
    static let undrawn = ["fiddler", "egret", "sparkles"]

    // Where a surf or pier angler meets each one, over the cross-section: how far out (of the picture's width: the wash at
    // .55, the trough .63, the bar .71, past it .8, the pier's pilings .93) and how deep (0 the surface, 1 the bottom).
    static let lies: [String: (CGFloat, CGFloat)] = [
        "pompano": (0.55, 0.9), "whiting": (0.59, 1), "stingray": (0.57, 1), "ray": (0.6, 1), "reddrum": (0.63, 1),
        "spot": (0.64, 0.9), "croaker": (0.66, 1), "flounder": (0.91, 1), "blackdrum": (0.93, 1), "puffer": (0.95, 1),
        "speckledtrout": (0.9, 0.5), "sheepshead": (0.93, 0.55), "bluefish": (0.82, 0.15), "spanish": (0.86, 0.15),
        "kingmackerel": (0.95, 0.15), "weakfish": (0.8, 0.9), "smallshark": (0.8, 0.85), "dogfish": (0.77, 0.95),
        "jelly": (0.76, 0.1), "combjelly": (0.68, 0.15),
    ]

    // In the scene, the way a walker sees it, which for some is nothing like the portrait beside its name.
    // false: the portrait already has the right pose for where it is put.
    func posed(_ name: String, _ rect: NSRect) -> Bool {
        let k = min(rect.width / 36, rect.height / 28)
        func at(_ x: CGFloat, _ y: CGFloat) -> NSPoint { NSPoint(x: rect.midX + (x - 18) * k, y: rect.midY + (y - 14) * k) }
        // a closed shape: a start, then points to line to (2 numbers) or curves (6: two controls and the end)
        func fill(_ color: NSColor, _ parts: [CGFloat]...) {
            let path = NSBezierPath()
            path.move(to: at(parts[0][0], parts[0][1]))
            for part in parts.dropFirst() {
                if part.count == 6 {
                    path.curve(to: at(part[4], part[5]), controlPoint1: at(part[0], part[1]), controlPoint2: at(part[2], part[3]))
                } else {
                    path.line(to: at(part[0], part[1]))
                }
            }
            color.setFill()
            path.fill()
        }
        func dot(_ color: NSColor, _ x: CGFloat, _ y: CGFloat, _ w: CGFloat, _ h: CGFloat) {
            color.setFill()
            NSBezierPath(ovalIn: NSRect(x: at(x - w / 2, y - h / 2).x, y: at(x - w / 2, y - h / 2).y, width: w * k, height: h * k)).fill()
        }
        let foam = rgb(0xeaf6ff, 0.85), back = rgb(0x8c96a8), shade = rgb(0x565e72)
        let ink = rgb(0x1b1d28), white = rgb(0xf7f5ea)
        switch name {
        case "pelican":  // three in a line: head drawn back on the shoulders, the long bill down the breast, wings up
            for (dx, dy) in [(-11.5, 6), (1, 0), (13.5, -6)] as [(CGFloat, CGFloat)] {
                func p(_ x: CGFloat, _ y: CGFloat) -> [CGFloat] { [18 + dx + x * 0.62, 14 + dy + y * 0.62] }
                func c(_ a: CGFloat, _ b: CGFloat, _ c: CGFloat, _ d: CGFloat, _ e: CGFloat, _ f: CGFloat) -> [CGFloat] {
                    p(a, b) + p(c, d) + p(e, f)
                }
                fill(rgb(0x7a6a60), p(-4, 0), c(-4, -5, -2, -9, 2, -12), c(1, -8, 1, -4, 2, 0))  // the far wing
                fill(rgb(0xa8978a), p(-6, -1), c(-2, -2, 4, -2, 8, 0), p(11, 0), p(9, 2), c(4, 4, -3, 4, -6, 1))
                fill(rgb(0xa8978a), p(-8, -3), p(-4, -1.5), p(-6, 1))  // neck
                fill(rgb(0x8f7d70), p(-2, -0.5), c(-2.5, -5, -0.5, -8.5, 1.5, -9.5), c(5, -10, 9, -12, 13, -14), c(9, -9, 6, -4, 5, 0.5))  // the near wing
                fill(rgb(0x3d3330), p(6, -11), p(13, -14), p(9.5, -9.5))  // its dark tip
                dot(rgb(0xf3ead2), 18 + dx - 4.6, 14 + dy - 1.9, 2.8, 2.6)
                fill(rgb(0xd9a65c), p(-8.5, -4.6), p(-15, 1.6), p(-14.4, 2.4), c(-11, 0.5, -8, 0, -6.5, -1.6))  // bill, pouch
                dot(ink, 18 + dx - 5, 14 + dy - 2.3, 0.7, 0.7)
            }
        case "scoter":  // dark ducks in a string, necks out, low and fast
            for (dx, dy, up) in [(-11.5, 4, -1), (1, 0, 1), (13.5, -3, -1)] as [(CGFloat, CGFloat, CGFloat)] {
                func p(_ x: CGFloat, _ y: CGFloat) -> [CGFloat] { [18 + dx + x * 0.72, 14 + dy + y * 0.72] }
                func c(_ a: CGFloat, _ b: CGFloat, _ c: CGFloat, _ d: CGFloat, _ e: CGFloat, _ f: CGFloat) -> [CGFloat] {
                    p(a, b) + p(c, d) + p(e, f)
                }
                let black = rgb(0x0f1018)
                fill(black, p(-6, -1.2), c(-3, -1, -2, -2.6, 2, -2.4), p(8, -0.5), c(6, 0, 4, 2.6, 0, 2.4), c(-3, 2.2, -4, 1, -6, 1))
                fill(black, p(-2, -1), c(-1, 3 * up - 2, 1, 6 * up - 1, 4, 8 * up), c(4, 4 * up, 3.5, 2 * up, 3, 0))  // wing
                dot(black, 18 + dx - 4.6, 14 + dy - 0.2, 3.2, 2.7)
                fill(rgb(0xf09a4a), p(-8, -1), p(-11, 0.6), p(-8, 1.2))
                dot(white, 18 + dx - 3.6, 14 + dy - 0.7, 1.1, 0.9)  // the surf scoter's white nape
            }
        case "gannet":  // the plunge: an arrow, wings swept back, just above the water
            let turn = NSAffineTransform()
            turn.translateX(by: rect.midX, yBy: rect.midY)
            turn.rotate(byDegrees: 22)
            turn.translateX(by: -rect.midX, yBy: -rect.midY)
            NSGraphicsContext.saveGraphicsState()
            turn.concat()
            for side in [-1, 1] as [CGFloat] {  // the wings, black at the tips
                fill(rgb(0xf7f5ea), [18 + side * 1.5, 13], [18 + side * 9, 6, 18 + side * 9, 4, 18 + side * 8, 0],
                     [18 + side * 5, 5, 18 + side * 2, 7, 18 + side, 8])
                fill(rgb(0x20232f), [18 + side * 8, 0], [18 + side * 9, 5.5], [18 + side * 6, 4.5])
            }
            fill(rgb(0xf7f5ea), [18, 20], [14.5, 16, 15.5, 9, 18, 2], [20.5, 9, 21.5, 16, 18, 20])
            dot(rgb(0xf2d58a), 18, 16.5, 3.4, 4)
            fill(rgb(0x9fb0c0), [16.9, 18], [18, 23], [19.1, 18])
            dot(ink, 17.2, 17, 0.8, 0.8)
            NSGraphicsContext.restoreGraphicsState()
            for (x, y) in [(9, 26), (14, 25), (10.5, 23)] as [(CGFloat, CGFloat)] { dot(foam, x, y, 1.2, 1.6) }
            dot(foam, 13, 27, 11, 1.4)
        case "dolphin":  // backs arched as they roll, the fin swept back, one behind another
            for (x, y, s) in [(6, 17, 0.7), (19, 20, 1.0), (31, 16, 0.65)] as [(CGFloat, CGFloat, CGFloat)] {
                fill(back, [x - 9 * s, y + 3 * s], [x - 5 * s, y - 3 * s, x + 4 * s, y - 3 * s, x + 9 * s, y + 3 * s])
                fill(back, [x - 3 * s, y - s], [x - s, y - 6 * s, x + s, y - 7 * s, x + 4.5 * s, y - 7 * s],
                     [x + 3.5 * s, y - 5.5 * s, x + 3.5 * s, y - 3.5 * s, x + 4.5 * s, y - s])
                dot(foam, x, y + 3 * s, 20 * s, 1.6)
            }
        case "humpback":  // the flukes going under
            fill(shade, [16, 23], [17, 17, 17, 14, 17, 12], [14, 9, 8, 9, 3, 3], [10, 5, 15, 5, 18, 9], [21, 5, 26, 5, 33, 3],
                 [28, 9, 22, 9, 19, 12], [19, 16, 19, 19, 21, 23])
            dot(foam, 18, 23.5, 16, 2.6)
            for (x, y) in [(10, 20), (26, 21), (7, 23), (29, 23)] as [(CGFloat, CGFloat)] { dot(foam, x, y, 1.6, 2.2) }
        case "whale", "rightwhale":  // a blow and a low back; the right whale's blow is a V and it has no back fin
            fill(shade, [6, 23], [11, 16, 25, 15, 33, 23])
            if name == "whale" { fill(shade, [23, 19], [28, 16.5], [28.5, 21]) }
            for side in (name == "rightwhale" ? [-1, 1] : [0]) as [CGFloat] {
                for i in 0..<5 {
                    let f = CGFloat(i)
                    dot(rgb(0xeaf6ff, 0.75 - 0.1 * f), 13 + side * (1.5 + 1.6 * f), 15 - 2.6 * f, 2.2 + 0.7 * f, 2.6 + 0.4 * f)
                }
            }
            dot(foam, 19, 23.5, 32, 2)
        case "seal":  // hauled out and asleep: a banana on the sand, head and hind flippers up
            dot(rgb(0x1e1410, 0.35), 18, 24, 32, 5)
            fill(rgb(0x9a9089), [4, 15], [8, 13, 11, 16, 13, 18], [18, 21, 24, 18, 29, 17], [31, 13], [33, 16], [36, 15], [33, 19],
                 [29, 24, 22, 25, 14, 24], [8, 23, 3, 20, 4, 15])
            dot(rgb(0x9a9089), 7, 16, 8, 7)
            dot(rgb(0x2a2430), 6, 14.8, 1.4, 1)
            dot(rgb(0x2a2430), 3.6, 16.6, 2, 1.6)
            for (x, y) in [(15, 21), (20, 22), (24, 20)] as [(CGFloat, CGFloat)] { dot(rgb(0x756b68), x, y, 2.4, 1.6) }
        case "royaltern":  // hovering over the water: long pointed wings, forked tail, the orange bill aimed down
            for side in [-1, 1] as [CGFloat] {
                fill(rgb(side < 0 ? 0xd5dee4 : 0xf0f3f5), [18, 11], [18 + side * 3, 3, 18 + side * 9, 0, 18 + side * 17, 1],
                     [18 + side * 10, 4, 18 + side * 7, 9, 18 + side, 15])
                fill(rgb(0x59616e), [18 + side * 17, 1], [18 + side * 12, 1.4], [18 + side * 10, 3.6])
            }
            fill(white, [18, 9], [22, 11, 22, 16, 20, 19], [23, 26], [19.5, 22], [18, 27], [17, 21], [14, 17, 14, 12, 18, 9])
            dot(white, 15.6, 14.6, 5.4, 5)
            fill(ink, [14, 12.4], [16, 11, 19, 12, 19.6, 14], [17, 13.4, 15, 13.4, 14, 12.4])
            fill(rgb(0xff8520), [13.2, 15], [15.4, 16.8], [9.5, 22.5])
            dot(ink, 15, 14.3, 0.9, 0.9)
        case "turtle", "seaturtle":  // a blunt head up for a breath and the crown of the shell, awash
            fill(rgb(0x8a5a3c), [14, 22], [17, 14, 29, 14, 33, 22])
            fill(rgb(0xb57b4f), [18, 22], [21, 17, 27, 17, 29, 22])
            fill(rgb(0xc99362), [7, 22], [6, 17, 7, 14, 10, 14], [13.5, 14, 13, 18, 12.5, 22])
            dot(ink, 9, 16.2, 1.2, 1.2)
            dot(foam, 20, 23, 30, 2)
            dot(foam, 10, 25, 9, 1.2)
        case "molecrab":  // dug in backwards in the swash: the feathery antennae leave V-shaped ripples
            for (x, y) in [(7, 21), (19, 16), (28, 23)] as [(CGFloat, CGFloat)] {
                for side in [-1, 1] as [CGFloat] {
                    for (gap, long) in [(1.6, 5.5), (4, 4)] as [(CGFloat, CGFloat)] {  // one behind another
                        fill(foam.withAlphaComponent(gap > 2 ? 0.45 : 0.8), [x, y + gap], [x + side * long, y + gap + long * 0.6],
                             [x + side * (long - 0.6), y + gap + long * 0.6 + 0.4], [x, y + gap + 0.9])
                    }
                }
                dot(rgb(0xd9c8af), x, y - 0.5, 3.4, 4)
                dot(ink, x - 0.8, y - 1.6, 0.8, 0.8)
                dot(ink, x + 0.8, y - 1.6, 0.8, 0.8)
            }
        case "coquina":  // thumbnail wedges, long and lopsided, standing as the wave leaves them
            let colors: [UInt32] = [0xffc372, 0xd6a0da, 0xf2e3c6, 0xf0907e, 0x9fb8e0, 0xf3d36a]
            for (i, spot) in ([(6, 18, 20), (13, 23, -35), (18, 16, 55), (23, 21, 10), (29, 17, -20), (31, 24, 40)] as
                              [(CGFloat, CGFloat, CGFloat)]).enumerated() {
                let turn = spot.2 * .pi / 180
                func r(_ x: CGFloat, _ y: CGFloat) -> [CGFloat] {
                    [spot.0 + x * cos(turn) - y * sin(turn), spot.1 + x * sin(turn) + y * cos(turn)]
                }
                fill(rgb(colors[i]), r(-4.5, 0.5), r(-1, -3) + r(3, -2.5) + r(3.5, 0), r(2, 2) + r(-2, 1.8) + r(-4.5, 0.5))
                fill(white.withAlphaComponent(0.6), r(-3.5, 0.4), r(2.6, -1.2), r(2.8, -0.4))
            }
        default:
            return false
        }
        return true
    }

    // Draws each animal once where it lives, the likeliest first and largest, clear of what is written and of the others.
    // One with no room in its own place is left to the list.
    static let butterflies: Set<String> = ["monarch", "butterfly"]
    static let dayActive = butterflies.union(["osprey", "royaltern", "gannet", "pelican"])
    static let small = butterflies.union(["coquina", "crab", "ghostcrab", "molecrab", "manowar", "jelly", "jellyfish", "combjelly"])
    static let smallFish: Set<String> = ["fish", "spot", "croaker", "puffer", "pompano", "whiting", "mullet", "leaper"]

    func inhabit(_ life: [Sighting], _ k: CGFloat, dark: Bool, kind: String, _ rooms: [Habitat: NSRect], _ taken: [NSRect], _ card: NSRect,
                 _ bed: (CGFloat) -> CGFloat) {
        var held = taken
        if let sky = rooms[.sky] {  // the corner under the place's name stays clear
            held.append(NSRect(x: sky.minX, y: sky.minY, width: 180, height: 60))
        }
        // the day's animals rest at night and in storms, butterflies in rain and snow too; skipped here so that the others keep their places
        for (n, one) in life.enumerated() where !Self.undrawn.contains(one.icon)
            && !(Self.dayActive.contains(one.icon) && (dark || kind == "storm"))
            && !(Self.butterflies.contains(one.icon) && (kind == "rain" || kind == "snow")) {
            let home = Habitat.allCases.first { Self.habitats[$0]?.split(separator: " ").contains(Substring(one.icon)) == true } ?? .water
            guard let room = rooms[home] else { continue }
            let low = home == .edge || home == .sand, found = home == .finds
            let small = found || Self.small.contains(one.icon)
            let base: CGFloat = small ? 13 : Self.smallFish.contains(one.icon) ? 20 : low && one.icon != "horseshoe" ? 24 : 33
            let width = base * k * (0.82 + 0.36 * CGFloat(min(max(one.chance, 0) / 40, 1))), high = width * 28 / 36
            guard room.width > width, room.height > high * 0.7 else { continue }
            // spots across the room in a fixed scattered order, so that the picture holds still; a fish takes the free spot
            // nearest to where it is caught
            let span: CGFloat = room.width - width, rise: CGFloat = max(room.height - high, 0)
            let seed = CGFloat(n)
            var spots: [NSPoint] = (0..<240).map { (i: Int) -> NSPoint in
                let step = CGFloat(i)
                let along: CGFloat = seed * 0.618 + step * 0.3819
                let up: CGFloat = seed * 0.417 + step * 0.7549
                let x: CGFloat = room.minX + along.truncatingRemainder(dividingBy: 1) * span
                let y: CGFloat = room.minY + up.truncatingRemainder(dividingBy: 1) * rise
                return NSPoint(x: x, y: y)
            }
            if home == .water, let (across, down) = Self.lies[one.icon] {
                let x = min(max(card.minX + card.width * across - width / 2, room.minX), room.maxX - width)
                let lowest = bed(x + width / 2) - high - 3
                let goal = NSPoint(x: x, y: room.minY + down * max(lowest - room.minY, 0))
                // depth matters more than the distance out: a bottom fish stays on the bottom
                let level: [NSPoint] = (0..<60).map { (i: Int) -> NSPoint in
                    let x: CGFloat = room.minX + CGFloat(i) / 59 * span
                    return NSPoint(x: x, y: goal.y)
                }
                let far = { (spot: NSPoint) -> CGFloat in hypot(spot.x - goal.x, (spot.y - goal.y) * 2) }
                let others: [NSPoint] = spots + level
                spots = [goal] + others
                if down >= 0.9 {  // a bottom fish never moves up for room: only along the bed, or to the list
                    spots = ([goal] + level).map { spot in
                        let floor = min(bed(spot.x), bed(spot.x + width / 2), bed(spot.x + width)) - high - 3
                        return NSPoint(x: spot.x, y: room.minY + down * max(floor - room.minY, 0))
                    }
                }
                spots.sort { far($0) < far($1) }
            }
            for spot in spots {
                let box = NSRect(origin: spot, size: NSSize(width: width, height: high))
                if held.contains(where: { $0.intersects(box.insetBy(dx: width * 0.06, dy: high * 0.08)) }) { continue }
                if home == .water && box.maxY > min(bed(box.minX), bed(box.midX), bed(box.maxX)) - 2 { continue }
                NSGraphicsContext.saveGraphicsState()
                if found {  // settled on the sand: a shadow under it, and turned as the water left it
                    rgb(0x1e1410, 0.35).setFill()
                    NSBezierPath(ovalIn: NSRect(x: box.minX + width * 0.08, y: box.maxY - high * 0.34, width: width * 0.84, height: high * 0.3)).fill()
                    let turn = NSAffineTransform()
                    turn.translateX(by: box.midX, yBy: box.midY)
                    turn.rotate(byDegrees: CGFloat(n * 47 % 50) - 25)
                    turn.translateX(by: -box.midX, yBy: -box.midY)
                    turn.concat()
                }
                defer { NSGraphicsContext.restoreGraphicsState() }
                let tint = rgb(0xcfeaf5, 0.8), middle = NSPoint(x: box.midX, y: box.midY)
                if !posed(one.icon, box) && !species(one.icon, box) && !creature(one.icon, middle, width * 0.8, tint) { icon(one.icon, box, width * 0.5, color: tint) }
                held.append(box)
                break
            }
        }
    }

    // The same water cut open from the side, the beach on the left: the tide, the waves and the depth in figures, on one scale
    func measure(_ scene: Scene, _ rect: NSRect, _ note: (String, NSPoint, Bool) -> Void, _ bold: (String, NSPoint, Type) -> Void,
                 _ stroke: ([NSPoint], NSColor, CGFloat, [CGFloat]) -> Void)
        -> (water: NSRect, taken: [NSRect], bed: (CGFloat) -> CGFloat) {
        let w = rect.width, x0 = rect.minX
        let ink = rgb(0xeff1f5, 0.85), tint = rgb(0x89dceb)
        NSGradient(starting: rgb(0x223052), ending: rgb(0x11162a))!.draw(in: rect, angle: 90)
        // the year's highest tide reaches the beach's top, the lowest its foot
        let scale = scene.stands.map { CGFloat($0.high - $0.low) } ?? 7
        let asked = scene.waves?.depth.flatMap { Double($0.prefix { $0 != " " }) }.flatMap { $0 > 0 ? CGFloat(min($0, 40)) : nil } ?? 10
        // the water's caption, by the year's range or the thermometer, has the bottom line to itself
        let below: CGFloat = scene.water != nil ? 24 : scene.water_c != nil ? 18 : 0  // the year's stands higher
        let top = rect.minY + 58 + max(rect.height - 176, 0) * 0.08, foot1 = (rect.maxY - 9 - below - top) / (max(scale, 1) + asked)
        let foot = top + max(scale, 1) * foot1, floor = foot + asked * foot1
        let shore = x0 + w * 0.42, deep = x0 + w * 0.56, fall = floor - foot
        let ground: [(CGFloat, CGFloat)] = [(x0, top - 15), (x0 + w * 0.35, top - 12), (shore, top), (deep, foot),
                                            (x0 + w * 0.63, foot + fall * 0.5), (x0 + w * 0.71, foot + fall * 0.22),
                                            (x0 + w * 0.86, floor), (x0 + w, floor + 2)]
        func sand(_ x: CGFloat) -> CGFloat {
            guard let i = ground.indices.dropLast().first(where: { x <= ground[$0 + 1].0 }) else { return ground.last!.1 }
            let (a, b) = (ground[i], ground[i + 1]), t = (x - a.0) / (b.0 - a.0)
            return a.1 + (b.1 - a.1) * (i >= 3 ? t * t * (3 - 2 * t) : t)
        }
        // kept on the beach: a height far outside the year's would take seconds to draw
        func height(_ feet: Double) -> CGFloat { min(max(foot - CGFloat(feet - (scene.stands?.low ?? 0)) * foot1, top), foot) }
        func reach(_ y: CGFloat) -> CGFloat { shore + (deep - shore) * (y - top) / (foot - top) }
        let sea = scene.stands.map { height($0.height) } ?? (top + foot) / 2, edge = reach(sea)
        let grow = min(max(w / 420, 1), 1.6)
        let tall = CGFloat(max(scene.waves?.height ?? 0, 0)) * foot1
        let length = CGFloat(min(max((scene.waves.flatMap { $0.period > 0 ? $0.period : nil } ?? 7) * 12, 80), 112)) * grow  // period 0: not known
        let middle = x0 + w * 0.76  // a trough, with a crest on either side

        // waves of the real height on the scale of the tide, that break where the water is too shallow
        let most = max((sea - rect.minY - 44) / 0.68, 4)  // what stands over them has to fit too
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
                }
            }
            for i in 0..<26 {  // spray where it breaks
                let x = edge + 4 + CGFloat(i) * 2.6, r = CGFloat(0.7 + Double(i % 4) * 0.35)
                rgb(0xffffff, 0.7 - CGFloat(i) * 0.02).setFill()
                NSBezierPath(ovalIn: NSRect(x: x, y: surface(x) - 1 - CGFloat((i * 7) % 5), width: r * 2, height: r * 2)).fill()
            }
        }
        let bed = stride(from: x0, through: x0 + w + 2, by: 3).map { NSPoint(x: $0, y: sand($0)) }
        rgb(0x2b2733).setFill()
        under(bed).fill()
        stroke(bed, rgb(0xd9bd94, 0.7), 1.2, [])
        for i in 0..<130 {  // the bed's grain
            let x = x0 + w * CGFloat((i * 61) % 131) / 131, deepness = rect.maxY - sand(x) - 4
            if deepness < 4 { continue }
            rgb(0xd9bd94, 0.18).setFill()
            NSBezierPath(ovalIn: NSRect(x: x, y: sand(x) + 3 + deepness * CGFloat((i * 29) % 97) / 97, width: 1.6, height: 1.6)).fill()
        }
        for part in [0.93, 0.975] as [CGFloat] {  // the pier's pilings, where the sheepshead graze
            let x = x0 + w * part
            stroke([NSPoint(x: x, y: sea - 12), NSPoint(x: x, y: sand(x))], rgb(0x7d6752), 4, [])
        }
        stroke([NSPoint(x: x0 + w * 0.915, y: sea - 12), NSPoint(x: x0 + w, y: sea - 12)], rgb(0x7d6752), 3, [])

        func dimension(_ a: NSPoint, _ b: NSPoint) {  // a line with a tick at each end, as on a drawing
            let tick = a.y == b.y ? NSPoint(x: 0, y: 4) : NSPoint(x: 4, y: 0)
            stroke([a, b], ink, 1, [])
            for end in [a, b] {
                stroke([NSPoint(x: end.x - tick.x, y: end.y - tick.y), NSPoint(x: end.x + tick.x, y: end.y + tick.y)], ink, 1, [])
            }
        }
        var figures: [NSRect] = []  // where something is written or measured
        let model = [("model seas", scene.waves?.text), ("assumed depth", scene.waves?.depth)]
            .compactMap { title, value in value.flatMap { $0.isEmpty ? nil : "\(title) \($0)" } }.joined(separator: "   ")
        if !model.isEmpty {
            note(model, NSPoint(x: x0 + 8, y: rect.minY + 4), false)
            figures.append(NSRect(x: x0 + 4, y: rect.minY + 2, width: CGFloat(model.count) * 6.8 + 8, height: 18))
        }
        if let tide = scene.tide, let to = tide.to, let until = tide.until, let togo = tide.togo {
            // this tide's whole swing as an upright dimension line in the sand; what is left of it is an arrow from the
            // water to the end it is going to, and there stands when it gets there
            let (up, down, x) = (height(to), height(tide.from), x0 + 58), goal = tide.rising ? up : down
            for y in [up, down] {
                let from = y == goal ? x + 20 + self.size(until, .body).width * 1.1 : x + 5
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
            bold(until, NSPoint(x: x + 12, y: (tide.rising ? high : low) - 9), .body)
            note(togo, NSPoint(x: x + 12, y: center - 7), false)
            bold(tide.level, NSPoint(x: edge + 1, y: sea - 18), .small)
            figures.append(NSRect(x: x0, y: min(up, center - 17) - 12, width: max(150, self.size(until, .body).width * 1.1 + 76),
                                  height: max(down, center + 17) - min(up, center - 17) + 24))
            figures.append(NSRect(x: edge - 2, y: sea - 20, width: self.size(tide.level, .small).width + 8, height: 18))
            let under = NSPoint(x: x0 + 8, y: max(down, center + 17) + 13)  // under the swing it measures
            note(tide.caption, under, false)
            figures.append(NSRect(x: x0 + 4, y: under.y - 2, width: self.size(tide.caption, .small).width * 1.15 + 8, height: 18))
            if let station = tide.station {  // whose prediction this is
                note(station, NSPoint(x: under.x, y: under.y + 15), false)
                figures.append(NSRect(x: x0 + 4, y: under.y + 13, width: self.size(station, .small).width * 1.15 + 8, height: 18))
            }
        } else if let tide = scene.tide {  // its turn is past: only the readings
            for (i, words) in [tide.caption, tide.level, tide.station].compactMap({ $0 }).enumerated() {
                let at = NSPoint(x: x0 + 8, y: rect.minY + 22 + CGFloat(i) * 16)
                note(words, at, false)
                figures.append(NSRect(x: x0 + 4, y: at.y - 2, width: self.size(words, .small).width * 1.15 + 8, height: 18))
            }
        }
        if let waves = scene.waves {  // measured where they are drawn
            let (first, second) = (middle - length / 2, middle + length / 2), crest = surface(second), trough = surface(middle)
            let over = crest - 7
            if let apart = waves.length {
                dimension(NSPoint(x: first, y: over), NSPoint(x: second, y: over))
                note(apart, NSPoint(x: middle - CGFloat(apart.count) * 3.4, y: over - 17), false)
            }
            if let far = waves.far, let longer = waves.offshore, longer > 1.1, waves.length != nil {
                // the same swell out in deep water, to the same scale as the one above: it runs off the picture
                let up = over - 26, end = first + length * CGFloat(longer), shown = min(end, x0 + w - 4)
                stroke([NSPoint(x: first, y: up), NSPoint(x: shown, y: up)], tint.withAlphaComponent(0.8), 1, end > shown ? [4, 3] : [])
                stroke([NSPoint(x: first, y: up - 4), NSPoint(x: first, y: up + 4)], tint, 1, [])
                stroke(end > shown ? [NSPoint(x: shown - 6, y: up - 4), NSPoint(x: shown, y: up), NSPoint(x: shown - 6, y: up + 4)]
                                   : [NSPoint(x: shown, y: up - 4), NSPoint(x: shown, y: up + 4)], tint, 1, [])
                let words = "\(far) offshore"
                note(words, NSPoint(x: min(middle, x0 + w - 8 - self.size(words, .small).width * 1.15), y: up - 15), false)
                figures.append(NSRect(x: first - 6, y: up - 18, width: shown - first + 12, height: 24))
            }
            figures.append(NSRect(x: middle - 45, y: over - 18, width: 90, height: trough - over + 36))
            stroke([NSPoint(x: first, y: crest), NSPoint(x: middle, y: crest)], ink.withAlphaComponent(0.5), 1, [2, 3])
            dimension(NSPoint(x: middle, y: crest), NSPoint(x: middle, y: trough))
            note(waves.text, NSPoint(x: middle - CGFloat(waves.text.count) * 3.4, y: trough + 3), false)
            if let every = waves.every, let depth = waves.depth {  // how often they come says most about how the water feels
                let x = stride(from: edge, to: x0 + w * 0.7, by: 1).first { sand($0) >= sea + asked * foot1 } ?? x0 + w * 0.7
                dimension(NSPoint(x: x, y: sea), NSPoint(x: x, y: sand(x)))
                note(depth, NSPoint(x: x - 7, y: sand(x) - 3), true)
                figures.append(NSRect(x: x - 56, y: sand(x) - 14, width: 62, height: 28))
                figures.append(NSRect(x: x - 5, y: sea, width: 10, height: max(sand(x) - sea, 0)))
                if waves.period > 0 {
                    var y = below > 0 ? min(trough + 18, rect.maxY - below - 30) : trough + 18  // clear of that line
                    if y < trough + 16 {  // no room under the height: over the length, and over the offshore one if drawn
                        y = over - (waves.offshore.map { $0 > 1.1 } == true && waves.far != nil && waves.length != nil ? 73 : 50)
                    }
                    figures.append(NSRect(x: middle - 26, y: y, width: 68, height: 30))
                    dial(NSPoint(x: middle - 9, y: y + 15), 9, waves.period / 20, tint)
                    bold(every, NSPoint(x: middle + 5, y: y + 6), .title)
                }
            }
        }
        if let year = scene.water {  // among the year's lowest and highest, as the animals' chances are
            let plate = NSRect(x: x0 + 8, y: rect.maxY - 27, width: min(w * 0.56, 278), height: 21)  // in the sand, clear of the fish
            rgb(0x11111b, 0.8).setFill()
            NSBezierPath(roundedRect: plate, xRadius: 6, yRadius: 6).fill()
            draw(year, Row(text: "", icon: "water.waves"), plate.insetBy(dx: 3, dy: 2))
            figures.append(plate)
            let words = year.now <= 15 ? "Modelled \u{b7} cold water" : "Modelled water"
            note(words, NSPoint(x: plate.maxX + 8, y: plate.minY + 3), false)
            figures.append(NSRect(x: plate.maxX + 4, y: plate.minY, width: self.size(words, .small).width * 1.15 + 8, height: 18))
        } else if let water = scene.water_c {  // on a thermometer standing on the bottom
            let x = x0 + w - 66, bulb = floor - 8, top = bulb - 21
            let tube = NSBezierPath(roundedRect: NSRect(x: x - 3, y: top, width: 6, height: bulb - top), xRadius: 3, yRadius: 3)
            tube.appendOval(in: NSRect(x: x - 5, y: bulb - 5, width: 10, height: 10))
            ink.setFill()
            tube.fill()
            let part = CGFloat(min(max(water / 32, 0.05), 1))
            warmth(water).setFill()
            NSBezierPath(ovalIn: NSRect(x: x - 3.5, y: bulb - 3.5, width: 7, height: 7)).fill()
            NSRect(x: x - 1.5, y: bulb - (bulb - top - 3) * part, width: 3, height: (bulb - top - 3) * part).fill()
            note(String(format: "%.0f\u{b0}C top", water), NSPoint(x: x + 9, y: bulb - 11), false)
            let words = water <= 15 ? "Modelled \u{b7} cold water" : "Modelled water"
            let wide = self.size(words, .small).width * 1.15 + 20
            note(words, NSPoint(x: x0 + w - wide, y: rect.maxY - 17), false)
            figures.append(NSRect(x: x0 + w - wide - 4, y: rect.maxY - 19, width: wide, height: 18))
            figures.append(NSRect(x: x - 8, y: top - 3, width: 48, height: bulb - top + 10))
        }
        return (NSRect(x: edge + 8, y: sea + 14, width: max(x0 + w - edge - 14, 0), height: max(floor - sea - 14, 0)), figures, sand)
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
// `fit`: every line on stdin must go on one line under an animal's name on this screen; the ones that do not, and 1
if arguments == ["fit"] {
    guard let screen = NSScreen.screens.first else { exit(2) }
    let board = BoardView(frame: NSRect(origin: .zero, size: screen.visibleFrame.size))
    var long = 0, widest: CGFloat = 0, count = 0
    while let text = readLine() {
        let width = ceil(board.size(text, .small).width)
        widest = max(widest, width)
        count += 1
        if width > board.noteRoom { print("\(Int(width)) > \(Int(board.noteRoom)): \(text)"); long += 1 }
    }
    print("\(count) lines, widest \(Int(widest)) of \(Int(board.noteRoom)) points, \(long) too long")
    exit(long > 0 ? 1 : 0)
}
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
