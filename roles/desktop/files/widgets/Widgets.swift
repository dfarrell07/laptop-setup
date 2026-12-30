// macOS desktop widgets: cards at the desktop's window level, under every window (AeroSpace does not manage them and
// clicks pass through). collect.py writes what they show; this only runs it and draws the file.
// Usage: desktop-widgets PYTHON collect.py CONFIG.json OUT.json
import AppKit

struct Mark: Decodable {
    let at: Double; let value: Double; let text: String; let detail: String?; let icon: String?
}
struct Chart: Decodable {
    let kind: String; let start: Double; let end: Double; let low: Double; let high: Double
    let runs: [[[Double]]]; let marks: [Mark]; let guide: [[[Double]]]?
}
struct Span: Decodable { let low: Double; let high: Double; let min: Double; let max: Double }
struct Row: Decodable {
    var blocked: Bool?
    let text: String
    var detail: String?, color: String?, icon: String?, left: Double?, target: Double?, range: Span?, chart: Chart?
    var legend: [[String]]?, body: [Row]?
    var lead: String?, name: String?, gap: Double?  // a list row
    var tall: Bool?  // ours, for a list with room: larger, and its text on as many lines as it needs
}
// What collect.py knows of the beach now. What is missing was not known, and is not drawn.
// The sun or the moon on its loop through the horizon: x where it is and to where it is heading, 0 left to 1 right; up in degrees
struct Body: Decodable { let up: Double; let x: Double?, to: Double?, below: Bool?, text: String?, lit: Double?, limb: Double? }
struct Air: Decodable { let text: String; let detail: String; let cloud: Double; let kind: String; let heavy: Bool }
struct Wind: Decodable { let speed: Double; let text: String; let across: Double? }
struct Waves: Decodable { let height: Double; let period: Double; let text: String; let every: String?, length: String?, depth: String? }
struct Tide: Decodable {
    let height: Double, low: Double, high: Double, from: Double, to: Double; let rising: Bool
    let top: String, bottom: String, level: String, togo: String, until: String
}
struct Scene: Decodable {
    var sun: Body?, moon: Body?, air: Air?, wind: Wind?, waves: Waves?, water_c: Double?
    var tide: Tide?, life: [String]?
}
// color: that of the detail
struct Card: Decodable { let title: String; var rows: [Row]; let column: Int?; var detail: String?, color: String?; var scene: Scene? }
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

// Draws three columns: the weather, what waits on the owner from top to bottom, and the agents with their tokens. On a
// screen too narrow for three, the agents' cards go under what waits, and share the height.
final class BoardView: NSView {
    var board = Board(generated: 0, cards: [])  // 0: nothing read yet
    let narrow: CGFloat = 420, wide: CGFloat = 1050, gap: CGFloat = 14, pad: CGFloat = 14, line: CGFloat = 20
    override var isFlipped: Bool { true }

    func text(_ s: String, _ rect: NSRect, _ size: CGFloat, _ color: NSColor, bold: Bool = false,
              align: NSTextAlignment = .left, mono: Bool = false, wrap: Bool = false) {
        let style = NSMutableParagraphStyle()
        style.alignment = align
        style.lineBreakMode = wrap ? .byWordWrapping : .byTruncatingTail
        let font = mono ? NSFont(name: "DejaVuSansMono", size: size) ?? .monospacedSystemFont(ofSize: size, weight: .regular)
            : .monospacedDigitSystemFont(ofSize: size, weight: bold ? .semibold : .regular)
        (s as NSString).draw(with: rect, options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine],
                             attributes: [.font: font, .foregroundColor: color, .paragraphStyle: style])
    }

    func size(_ s: String, _ size: CGFloat, in width: CGFloat = 10000) -> NSSize {
        (s as NSString).boundingRect(with: NSSize(width: width, height: 10000), options: .usesLineFragmentOrigin, attributes:
            [.font: NSFont.monospacedDigitSystemFont(ofSize: size, weight: .regular)]).size
    }

    // the height of a text on as many lines as it needs, up to most
    func wrapped(_ s: String, _ size: CGFloat, _ width: CGFloat, most: CGFloat = 3) -> CGFloat {
        ceil(min(self.size(s, size, in: width).height, self.size("x", size).height * most)) + 1
    }

    // where a list's name and text start
    func columns(_ width: CGFloat) -> (name: CGFloat, text: CGFloat) { width > 700 ? (144, 400) : (138, 330) }

    func height(_ row: Row, _ width: CGFloat) -> CGFloat {
        if row.name != nil {
            let lines = row.tall == true ? wrapped(row.text, 13, width - columns(width).text) + 9 : 22
            return lines + CGFloat(row.gap ?? 0) * (row.tall == true ? 1.6 : 1)
        }
        if let body = row.body { return body.reduce(30) { $0 + wrapped($1.text, 12.5, width) + 2 } }
        if let chart = row.chart { return chart.kind == "sea" ? 108 : chart.kind == "burn" ? 76 : 126 }
        if let legend = row.legend { return CGFloat(places(legend, width).last!.y) + 28 }
        return row.left != nil ? 42 : row.range != nil ? 27 : line
    }

    // where each part of a legend goes, on as many lines as they need
    func places(_ legend: [[String]], _ width: CGFloat) -> [NSPoint] {
        var x: CGFloat = 0, y: CGFloat = 0
        return legend.map { item in
            let wide = size(item[1], 11).width + 20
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

    // The points as a line in plot (the lowest value at its bottom): "heat" colors it by temperature under the marks' icons,
    // "sea" is the tide with a line at now and the next turns marked, "burn" what is left of a quota beside its guide.
    func draw(_ chart: Chart, _ rect: NSRect) {
        let heat = chart.kind == "heat", sea = chart.kind == "sea"
        let plot = heat ? NSRect(x: rect.minX + 12, y: rect.minY + 50, width: rect.width - 24, height: rect.height - 50 - 24)
            : sea ? NSRect(x: rect.minX, y: rect.minY + 18, width: rect.width, height: rect.height - 18 - 38)
            : NSRect(x: rect.minX, y: rect.minY + 4, width: rect.width, height: rect.height - 4 - 18)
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
        for run in chart.runs where run.count > 1 {
            let line = curve(run, 2), under = line.copy() as! NSBezierPath, foot = heat ? plot.maxY + 6 : plot.maxY
            under.line(to: NSPoint(x: at(run.last![0], 0).x, y: foot))
            under.line(to: NSPoint(x: at(run[0][0], 0).x, y: foot))
            NSGradient(starting: ink.withAlphaComponent(sea ? 0.22 : 0.14), ending: ink.withAlphaComponent(0))!.draw(in: under, angle: 90)
            if !heat {
                ink.setStroke()
                line.stroke()
            }
            for (a, b) in zip(run, run.dropFirst()) where heat {
                let piece = curve([a, b], 3)
                piece.lineCapStyle = .round
                warmth((a[1] + b[1]) / 2).setStroke()
                piece.stroke()
            }
        }
        for run in chart.guide ?? [] where run.count > 1 {
            let line = curve(run, 1.5)
            line.setLineDash([3, 3], count: 2, phase: 0)
            plain.withAlphaComponent(0.8).setStroke()
            line.stroke()
        }
        NSGraphicsContext.restoreGraphicsState()
        if chart.kind == "burn" {
            track.setFill()
            NSRect(x: plot.minX, y: plot.maxY, width: plot.width, height: 1).fill()
            let foot = NSRect(x: rect.minX, y: plot.maxY + 3, width: rect.width, height: 15), format = DateFormatter()
            format.dateFormat = "EEE HH:mm"
            text(format.string(from: Date(timeIntervalSince1970: chart.start)), foot, 11, dim)
            text("now", foot, 11, dim, align: .right)
            return
        }
        let here = at(now, 0).x
        if sea && now < chart.end {
            plain.withAlphaComponent(0.55).setFill()
            NSRect(x: here - 0.5, y: rect.minY + 16, width: 1, height: plot.maxY - rect.minY - 16).fill()
            text("now", NSRect(x: here - 20, y: rect.minY, width: 40, height: 15), 11, plain, align: .center)
            for run in chart.runs {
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
                text(mark.text, slot, 11.5, plain, bold: true, align: .center)
                text(mark.detail ?? "", slot.offsetBy(dx: 0, dy: 15), 11, dim, align: .center)
                continue
            }
            let slot = NSRect(x: min(max(point.x - 24, rect.minX - 12), rect.maxX - 36), y: 0, width: 48, height: 15)
            let spot = slot.offsetBy(dx: 0, dy: point.y - 20)
            if taken.intersects(spot.insetBy(dx: 4, dy: 0)) { continue }
            taken = spot
            if let name = mark.icon { icon(name, slot.offsetBy(dx: 0, dy: rect.minY + 7), 15) }
            text(mark.text, spot, 12, plain, bold: true, align: .center)
            text(mark.detail ?? "", slot.offsetBy(dx: 0, dy: rect.maxY - 17), 11, dim, align: .center)
        }
    }

    func draw(_ row: Row, _ rect: NSRect) {
        let color = row.color.flatMap { colors[$0] } ?? plain
        let detail = row.detail ?? ""
        if let name = row.name {  // a list: what it is under (once per group), its name, a few words
            let tall = row.tall == true, y = rect.minY + CGFloat(row.gap ?? 0) * (tall ? 1.6 : 1), at = columns(rect.width)
            if let symbol = row.icon { icon(symbol, NSRect(x: rect.minX, y: y + 1, width: 16, height: 16), 11) }
            text(row.lead ?? "", NSRect(x: rect.minX + 24, y: y, width: at.name - 24, height: 18), 13, plain)
            text(name, NSRect(x: rect.minX + at.name, y: y + 1, width: at.text - at.name - 12, height: 18), 12, color, mono: true)
            text(row.text, NSRect(x: rect.minX + at.text, y: y + (tall ? 0 : 1), width: rect.width - at.text, height: rect.maxY - y),
                 tall ? 13 : 12, row.color == nil ? dim : color, wrap: tall)
        } else if let body = row.body {  // a heading and what it says under it
            text(row.text, NSRect(x: rect.minX, y: rect.minY, width: rect.width - 70, height: line), 13, color, bold: true)
            let beside = min(size(row.text, 13).width * 1.06 + 12, rect.width - 60)  // bold is wider
            text(detail, NSRect(x: rect.minX + beside, y: rect.minY + 1, width: 60, height: line), 12, dim)
            var y = rect.minY + 20
            for part in body {
                let high = wrapped(part.text, 12.5, rect.width)
                text(part.text, NSRect(x: rect.minX, y: y, width: rect.width, height: high), 12.5,
                     part.color.flatMap { colors[$0] } ?? plain, wrap: true)
                y += high + 2
            }
        } else if let legend = row.legend {
            for (item, at) in zip(legend, places(legend, rect.width)) {
                let spot = NSPoint(x: rect.minX + at.x, y: rect.minY + at.y)
                (item[0] == "tick" ? plain : item[0] == "dim" ? track : colors[item[0]] ?? plain).setFill()
                let swatch = NSRect(x: spot.x, y: spot.y + 4, width: 14, height: 6)
                if item[0] == "tick" { NSRect(x: spot.x + 6, y: spot.y + 1, width: 2, height: 12).fill() }
                else if item[0] == "blocked" { rgb(0x9399b2).setFill(); bar(swatch).fill(); hatch(swatch) }
                else { bar(swatch).fill() }
                text(item[1], NSRect(x: spot.x + 19, y: spot.y, width: 300, height: 15), 11, dim)
            }
        } else if let range = row.range {  // a day: its icon, chance of rain and temperatures on all days' scale
            text(row.text, rect.offsetBy(dx: 0, dy: 3), 14, color)
            if let name = row.icon { icon(name, NSRect(x: rect.minX + 44, y: rect.minY, width: 28, height: 24), 17) }
            text(detail, NSRect(x: rect.minX + 78, y: rect.minY + 5, width: 40, height: 16), 12, rgb(0x89dceb))
            func degrees(_ value: Double, _ x: CGFloat, _ color: NSColor) {
                text(String(format: "%.0f°", value), NSRect(x: x, y: rect.minY + 3, width: 36, height: 18), 14, color,
                     align: .right)
            }
            degrees(range.low, rect.minX + 118, dim)
            degrees(range.high, rect.maxX - 36, plain)
            let full = NSRect(x: rect.minX + 166, y: rect.minY + 9, width: rect.width - 166 - 44, height: 7)
            track.setFill()
            bar(full).fill()
            let scale = range.max > range.min ? full.width / CGFloat(range.max - range.min) : 0
            let part = NSRect(x: full.minX + CGFloat(range.low - range.min) * scale, y: full.minY,
                              width: max(CGFloat(range.high - range.low) * scale, full.height), height: full.height)
            NSGradient(starting: warmth(range.low), ending: warmth(range.high))!.draw(in: bar(part), angle: 0)
        } else {
            let size: CGFloat = row.left == nil ? 13 : 14
            let taken = detail.isEmpty ? 0 : 12 + (detail as NSString).size(
                withAttributes: [.font: NSFont.monospacedDigitSystemFont(ofSize: 13, weight: .regular)]).width
            var start = rect.minX
            if let name = row.icon {
                let spot = NSRect(x: rect.minX, y: rect.minY, width: 18, height: 17)
                if !creature(name, NSPoint(x: spot.midX, y: spot.midY), 15, rgb(0x89dceb)) {
                    icon(name, spot, 13, color: row.color == nil ? rgb(0x89dceb) : color)
                }
                start += 28
            }
            text(row.text, NSRect(x: start, y: rect.minY, width: rect.maxX - start - taken, height: line), size, color,
                 bold: row.left != nil)
            text(detail, NSRect(x: rect.minX, y: rect.minY, width: rect.width, height: line), 13,
                 row.color == nil ? dim : color, align: .right)
        }
        if let chart = row.chart {
            draw(chart, NSRect(x: rect.minX, y: rect.minY, width: rect.width, height: rect.height - 8))
        }
        if let left = row.left {  // a meter: the part left, and a tick where an even spend would be
            let full = NSRect(x: rect.minX, y: rect.minY + 22, width: rect.width, height: 8)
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
                                  width: 2, height: 12)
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

    // of what stands over the rows: the title, or the picture that holds it
    func head(_ card: Card) -> CGFloat { card.scene == nil ? pad + 24 : 424 + min(max(bounds.height - 900, 0) * 0.5, 90) }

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
        let beside = bounds.width - narrow * 2 - gap * 4, three = beside >= 600  // else too narrow to read a list in
        let middle = min(wide, three ? beside : beside + narrow + gap)
        let start = three ? gap + (beside - middle) / 2 : gap
        let weather = cards.filter { $0.column == nil }, waiting = cards.filter { $0.column == 2 }
        let agents = cards.filter { $0.column == 3 }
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
        stack(weather, start, narrow)
        y = gap
        let x = start + narrow + gap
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
                label(card.title, title, 14, bold: true)
            } else {
                text(card.title, title, 14, rgb(0x89b4fa), bold: true)
            }
            text(card.detail ?? "", title, 13, card.color.flatMap { colors[$0] } ?? dim, align: .right)
            var top = rect.minY + head(card)
            for row in card.rows {
                let high = height(row, rect.width - pad * 2)
                draw(row, NSRect(x: rect.minX + pad, y: top, width: rect.width - pad * 2, height: high))
                top += high
            }
        }
    }
}

// The beach from the side, land on the left and the sea on the right, under the sky as seen toward the equator.
extension BoardView {
    // Text on the picture, legible on any sky
    func label(_ s: String, _ rect: NSRect, _ size: CGFloat, bold: Bool = false, align: NSTextAlignment = .left,
               mono: Bool = false) {
        NSGraphicsContext.saveGraphicsState()
        let shadow = NSShadow()
        shadow.shadowColor = rgb(0x11111b, 0.75)
        shadow.shadowBlurRadius = 3
        shadow.set()
        text(s, rect, size, rgb(0xeff1f5), bold: bold, align: align, mono: mono)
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

    func draw(_ scene: Scene, _ rect: NSRect) {
        let w = rect.width, x0 = rect.minX, y0 = rect.minY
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
            let wide = CGFloat(s.count) * 7, box = NSRect(x: right ? at.x - wide : at.x, y: at.y, width: wide, height: 15)
            label(s, box.insetBy(dx: -1, dy: 0), 11.5, align: right ? .right : .left, mono: true)
            taken.append(box)
        }
        func bold(_ s: String, _ at: NSPoint, _ points: CGFloat) {
            let extent = self.size(s, points), box = NSRect(x: at.x, y: at.y, width: extent.width * 1.1 + 2, height: extent.height)
            label(s, box, points, bold: true)
            taken.append(box)
        }
        let up = scene.sun?.up ?? 20, cloud = scene.air?.cloud ?? 0
        let light = ease((up + 10) / 18), dark = ease((-up - 4) / 8)

        // the beach's shape: the year's highest tide reaches its top, the lowest its foot
        let more = rect.height - 414  // of the room a tall screen has, a part goes to each of the sky, the tide and the ground
        let top = y0 + 150 + more * 0.4, foot = top + 75 + more * 0.3, shore = x0 + w * 0.2, deep = x0 + w * 0.56
        let scale = scene.tide.map { CGFloat($0.high - $0.low) } ?? 7
        let foot1 = (foot - top) / max(scale, 1)  // one foot of height
        let asked = scene.waves?.depth.flatMap { Double($0.prefix { $0 != " " }) }.map { CGFloat($0) } ?? 10
        let floor = min(foot + asked * foot1 + 3, rect.maxY - 60)  // deep enough for the waves' depth at the lowest tide
        let ground: [(CGFloat, CGFloat)] = [(x0, top - 30), (x0 + w * 0.05, top - 36), (x0 + w * 0.1, top - 33),
                                            (x0 + w * 0.15, top - 10), (shore, top), (deep, foot), (x0 + w * 0.7, floor), (x0 + w, floor + 3)]
        func sand(_ x: CGFloat) -> CGFloat {
            guard let i = ground.indices.dropLast().first(where: { x <= ground[$0 + 1].0 }) else { return ground.last!.1 }
            let (a, b) = (ground[i], ground[i + 1])
            let t = (x - a.0) / (b.0 - a.0)
            return a.1 + (b.1 - a.1) * (i < 4 || i == 5 ? t * t * (3 - 2 * t) : t)
        }
        // kept on the beach: a height far outside the year's would take seconds to draw
        func height(_ feet: Double) -> CGFloat { min(max(foot - CGFloat(feet - (scene.tide?.low ?? 0)) * foot1, top), foot) }
        func reach(_ y: CGFloat) -> CGFloat { shore + (deep - shore) * (y - top) / (foot - top) }
        let sea = scene.tide.map { height($0.height) } ?? (top + foot) / 2
        let edge = reach(sea)
        let tall = CGFloat(scene.waves?.height ?? 0) * foot1, length = CGFloat(min(max((scene.waves?.period ?? 7) * 12, 80), 130))
        let middle = x0 + w * 0.76  // of the sea: a trough, with a crest on either side

        NSGraphicsContext.saveGraphicsState()
        let corner: CGFloat = 12
        let frame = NSBezierPath(roundedRect: NSRect(x: x0, y: y0, width: w, height: rect.height + corner),
                                 xRadius: corner, yRadius: corner)
        frame.addClip()
        NSBezierPath(rect: rect).addClip()

        func written(_ x: CGFloat, _ y: CGFloat) -> Bool { x < w * 0.45 && y < 92 }  // the temperature's corner: no stars or rain

        // sky: by the sun's height, greyed by the clouds
        func sky(_ night: UInt32, _ dusk: UInt32, _ day: UInt32, _ grey: UInt32, _ greyNight: UInt32) -> NSColor {
            let clear = up < -3 ? mix(night, dusk, (up + 15) / 12) : mix(dusk, day, (up + 3) / 13)
            return clear.blended(withFraction: CGFloat(cloud * 0.8), of: mix(greyNight, grey, light))!
        }
        let zenith = scene.sun == nil ? rgb(0x363a4f) : sky(0x0f1020, 0x2b3566, 0x2d68a6, 0x586a80, 0x181926)
        let horizon = scene.sun == nil ? rgb(0x5b6078) : sky(0x24305a, 0xe08e79, 0x97c6df, 0x98a5b1, 0x2f3347)
        horizon.setFill()
        rect.fill()
        NSGradient(starting: zenith, ending: horizon)!.draw(in: NSRect(x: x0, y: y0, width: w, height: sea - y0), angle: 90)
        if scene.sun != nil, dark > 0 {
            for i in 0..<60 where !written(scatter(i, 1) * w, scatter(i, 2) * 160) {
                let r = 0.5 + scatter(i, 3) * 0.7
                rgb(0xf5f5ff, CGFloat(dark * (1 - cloud)) * (0.35 + scatter(i, 4) * 0.6)).setFill()
                NSBezierPath(ovalIn: NSRect(x: x0 + scatter(i, 1) * w, y: y0 + scatter(i, 2) * 160, width: r * 2,
                                            height: r * 2)).fill()
            }
        }
        // Where the sun and the moon are on their loops, one inside the other so that they never meet. The horizon halves a loop
        // by time: the dots are the way left to it, and end where the sun or the moon will rise or set.
        func loop(_ x: Double, _ below: Bool, _ inner: Bool) -> NSPoint {
            let wide: CGFloat = inner ? 64 : 93, less: CGFloat = inner ? 30 : 0, a = CGFloat(x) * .pi
            return NSPoint(x: middle - wide * cos(a), y: below ? sea + (rect.maxY - 24 - sea - less) * sin(a) : sea - (sea - y0 - 26 - less) * sin(a))
        }
        func way(_ body: Body, _ inner: Bool) -> NSPoint? {
            guard let x = body.x, let to = body.to, let below = body.below else { return nil }
            let path = NSBezierPath()
            path.move(to: loop(x, below, inner))
            for i in 1...40 { path.line(to: loop(x + (to - x) * Double(i) / 40, below, inner)) }
            path.setLineDash([1.5, 4], count: 2, phase: 0)
            rgb(0xeff1f5, 0.6).set()
            path.stroke()
            let end = loop(to, below, inner)
            NSBezierPath(ovalIn: NSRect(x: end.x - 2.5, y: end.y - 2.5, width: 5, height: 5)).fill()
            return loop(x, below, inner)
        }
        func sun(_ p: NSPoint, _ below: Bool) {  // under the horizon without its glow
            let color = mix(0xffb27a, 0xffe9a8, up / 18), bright = below ? 0.6 : CGFloat(1 - cloud * 0.4)
            if !below {
                NSGradient(starting: color.withAlphaComponent(0.55 * bright), ending: color.withAlphaComponent(0))!
                    .draw(fromCenter: p, radius: 0, toCenter: p, radius: 40, options: [])
            }
            color.withAlphaComponent(bright).setFill()
            NSBezierPath(ovalIn: NSRect(x: p.x - 10, y: p.y - 10, width: 20, height: 20)).fill()
            color.withAlphaComponent(bright).setStroke()
            for i in 0..<12 {  // rays: no moon has them
                let a = CGFloat(i) * .pi / 6, ray = NSBezierPath()
                ray.move(to: NSPoint(x: p.x + 13.5 * cos(a), y: p.y + 13.5 * sin(a)))
                ray.line(to: NSPoint(x: p.x + 17.5 * cos(a), y: p.y + 17.5 * sin(a)))
                ray.lineWidth = 1.6
                ray.lineCapStyle = .round
                ray.stroke()
            }
        }

        // clouds: as many as cover the sky
        let away = CGFloat(scene.wind?.across ?? 0) * CGFloat(min(scene.wind?.speed ?? 0, 40) / 40)  // 1: a gale out to sea
        let spots: [(CGFloat, CGFloat, CGFloat)] = [(0.8, 74, 1.25), (0.57, 58, 0.95), (0.5, 102, 0.8), (0.69, 112, 1.1),
                                                    (0.98, 104, 1.05), (0.88, 134, 0.8)]
        for (x, y, size) in spots.prefix(Int((cloud * 6).rounded())) {
            let puff = NSBezierPath()
            puff.windingRule = .nonZero
            for (dx, dy, r) in [(-20, 0, 9), (-8, -7, 13), (8, -4, 11), (20, 1, 8)] as [(CGFloat, CGFloat, CGFloat)] {
                puff.appendOval(in: NSRect(x: x0 + w * x + (dx - r) * size, y: y0 + y + (dy - r) * size,
                                           width: r * 2 * size, height: r * 2 * size))
            }
            puff.appendRoundedRect(NSRect(x: x0 + w * x - 29 * size, y: y0 + y, width: 57 * size, height: 9 * size),
                                   xRadius: 4.5 * size, yRadius: 4.5 * size)
            let stormy = scene.air?.kind == "storm" || scene.air?.heavy == true
            mix(stormy ? 0x313244 : 0x45495f, stormy ? 0x4c5769 : 0xdfe6ec, light).withAlphaComponent(0.62 + 0.3 * CGFloat(dark)).setFill()
            puff.fill()
        }
        let kind = scene.air?.kind ?? ""
        if kind == "storm" { icon("bolt.fill", NSRect(x: x0 + w * 0.7, y: y0 + 112, width: 30, height: 40), 26) }
        if kind == "rain" || kind == "storm" || kind == "snow" {
            for i in 0..<(scene.air?.heavy == true ? 110 : 50) {
                let p = NSPoint(x: x0 + scatter(i, 5) * w, y: y0 + 40 + scatter(i, 6) * (sea - y0 - 40))
                if written(p.x - x0, p.y - y0) { continue }
                if kind == "snow" {
                    rgb(0xffffff, 0.8).setFill()
                    NSBezierPath(ovalIn: NSRect(x: p.x, y: p.y, width: 2.6, height: 2.6)).fill()
                } else {
                    let drop = NSBezierPath()
                    drop.move(to: p)
                    drop.line(to: NSPoint(x: p.x + away * 14, y: p.y + 10))
                    rgb(0xbfe3f5, 0.55).setStroke()
                    drop.stroke()
                }
            }
        }

        // the sea: waves of the real height, on the scale of the tide, that break where the water is too shallow
        func size(_ x: CGFloat) -> CGFloat {
            let offshore = tall * CGFloat(ease(Double((x - x0 - w * 0.55) / (w * 0.2))))
            return min(tall, max(sand(x) - sea, 0) * 0.55 + offshore, 78)
        }
        func crest(_ x: CGFloat, _ shift: CGFloat = 0) -> CGFloat {  // 0 in a trough, 1 on top
            let turn = (x - middle - length / 2) / length * 2 * .pi + shift
            let near = Double(1 - min(max((x - edge) / (w * 0.5), 0), 1))
            // it leans toward the beach as it nears it
            return pow((1 + cos(turn + CGFloat(near * 0.5) * sin(turn))) / 2, CGFloat(1.6 + near * 1.6))
        }
        func surface(_ x: CGFloat) -> CGFloat { sea - size(x) * (crest(x) - 0.32) }
        // the swell farther out, its crests in the near troughs; it meets the near water at the beach
        func swell(_ x: CGFloat) -> CGFloat {
            sea - 9 * CGFloat(ease(Double((x - edge) / (w * 0.35)))) - size(x) * 0.7 * (crest(x, .pi) - 0.32)
        }
        let line = NSBezierPath()
        let xs = Array(stride(from: edge - 6, through: x0 + w + 2, by: 2))
        for (i, x) in xs.enumerated() {
            let p = NSPoint(x: x, y: surface(x))
            i == 0 ? line.move(to: p) : line.line(to: p)
        }
        let water = line.copy() as! NSBezierPath
        water.line(to: NSPoint(x: x0 + w + 2, y: rect.maxY))
        water.line(to: NSPoint(x: edge - 6, y: rect.maxY))
        water.close()
        let life = scene.life ?? []
        let clear = ![(scene.sun, false), (scene.moon, true)].contains { body, inner in  // the right end of the loops
            guard let x = body?.x, let below = body?.below else { return false }
            let p = loop(x, below, inner)
            return p.x > x0 + w - 70 && abs(p.y - sea) < 60
        }
        if clear, let swimmer = life.first(where: { ["whale", "dolphin", "seal", "shark"].contains($0) }) {
            // breaking the surface: the water drawn next hides the rest of it
            let x = min(middle + length, x0 + w - 22)  // in the trough past the second crest
            let y = min(swell(x), surface(x - 16), surface(x + 16))
            creature(swimmer, NSPoint(x: x, y: y - (swimmer == "whale" ? 9 : 3)), swimmer == "whale" ? 34 : 26,
                     mix(0x8494b8, 0x35506b, light))
        }
        let far = NSBezierPath()
        far.move(to: NSPoint(x: edge, y: rect.maxY))
        for x in xs where x >= edge { far.line(to: NSPoint(x: x, y: swell(x))) }
        far.line(to: NSPoint(x: x0 + w + 2, y: rect.maxY))
        far.close()
        mix(0x2a4770, 0x7db7cf, light).blended(withFraction: CGFloat(cloud * 0.3), of: mix(0x2f3347, 0x8296a5, light))!.setFill()
        far.fill()
        NSGradient(starting: mix(0x35608a, 0x4fa3c4, light).withAlphaComponent(0.93), ending: mix(0x131d38, 0x1b4a7d, light))!
            .draw(in: water, angle: 90)
        if clear, let diver = life.first(where: { ["fish", "jellyfish"].contains($0) }) {
            creature(diver, NSPoint(x: x0 + w - 15, y: sea + size(x0 + w - 15) * 0.32 + 26), 15, rgb(0xcfeaf5, 0.6))
        }
        rgb(0xbfeaf5, 0.9).setStroke()
        line.lineWidth = 1.4
        line.stroke()
        // foam: on crests in water too shallow for them, and whitecaps offshore from a fresh breeze on
        let breeze = (scene.wind?.speed ?? 0) >= 13
        for x in xs where x > edge && size(x) > 2.5 && crest(x) > 0.6 {
            let broken = size(x) < tall * 0.9 && size(x) < 77
            guard broken || breeze && crest(x) > 0.8 else { continue }
            let r = (broken ? min(size(x) / 6, 3.4, (tall * 0.9 - size(x)) * 0.8) : 1.6) * (crest(x) - 0.5) * 2 * (0.8 + scatter(Int(x), 7) * 0.4)
            rgb(0xffffff, 0.9).setFill()
            NSBezierPath(ovalIn: NSRect(x: x - r, y: surface(x) - r * 0.6, width: r * 2, height: r * 2)).fill()
        }

        // the sand, wet as far as the last high tide came while the water goes out
        let bed = NSBezierPath()
        bed.move(to: NSPoint(x: x0, y: rect.maxY))
        for x in stride(from: x0, through: x0 + w, by: 3) { bed.line(to: NSPoint(x: x, y: sand(x))) }
        bed.line(to: NSPoint(x: x0 + w, y: rect.maxY))
        bed.close()
        NSGradient(starting: mix(0x6a6072, 0xd9bd94, light * (1 - cloud * 0.25)), ending: mix(0x2c2a3c, 0x6d5a50, light))!
            .draw(in: bed, angle: 90)
        func along(_ from: CGFloat, _ to: CGFloat, _ depth: CGFloat, _ width: CGFloat, _ color: NSColor, dash: Bool = false) {
            guard to > from else { return }
            let path = NSBezierPath()
            path.move(to: NSPoint(x: from, y: sand(from) + depth))
            for x in stride(from: from, to: to, by: 2) { path.line(to: NSPoint(x: x, y: sand(x) + depth)) }
            path.line(to: NSPoint(x: to, y: sand(to) + depth))
            path.lineWidth = width
            if dash { path.setLineDash([3, 3], count: 2, phase: 0) }
            color.setStroke()
            path.stroke()
        }
        // above the water, as far as this tide's high: wet sand while it goes out, what it has yet to cover (dashed) coming in
        if let tide = scene.tide {
            along(reach(height(tide.to)), edge, 2.5, 5, mix(0x3f3a4c, 0x8a6f58, light), dash: tide.rising)
        }
        along(edge - 6, edge + 8, -0.5, 2, rgb(0xffffff, 0.8))

        // the dune's grass and the windsock follow the wind
        let bend = CGFloat(min((scene.wind?.speed ?? 0) / 30, 1)) * CGFloat(scene.wind?.across ?? 0)
        for i in 0..<17 {
            let x = x0 + 3 + CGFloat(i) * 3, tall = 11 + scatter(i, 11) * 10
            let blade = NSBezierPath()
            blade.move(to: NSPoint(x: x, y: sand(x) + 1))
            let tip = NSPoint(x: x + (scatter(i, 12) - 0.5) * 7 + bend * 16, y: sand(x) - tall * (1 - abs(bend) * 0.35))
            blade.curve(to: tip, controlPoint1: NSPoint(x: x, y: sand(x) - tall * 0.5),
                        controlPoint2: NSPoint(x: (x + tip.x) / 2, y: tip.y))
            blade.lineWidth = 1.2
            mix(0x5c7068, 0x7d9a5b, light).setStroke()
            blade.stroke()
        }
        if let wind = scene.wind {
            var beside = NSPoint(x: x0 + pad, y: y0 + 91)
            if let across = wind.across {
                let pole = NSPoint(x: x0 + w * 0.07, y: sand(x0 + w * 0.07)), top = pole.y - 24
                rgb(0xeff1f5, 0.9).setStroke()
                let mast = NSBezierPath()
                mast.lineWidth = 1.5
                mast.move(to: pole)
                mast.line(to: NSPoint(x: pole.x, y: top - 6))
                mast.stroke()
                // it hangs in a calm, stands out from 17 mph (15 knots), and is short when the wind blows along the beach
                let droop = (1 - CGFloat(min(wind.speed / 17, 1))) * 1.3
                let along = NSPoint(x: 34 * cos(droop) * CGFloat(across < 0 ? min(across, -0.5) : max(across, 0.5)), y: 34 * sin(droop))
                let long = max(hypot(along.x, along.y), 1)
                func side(_ part: CGFloat, _ sign: CGFloat) -> NSPoint {  // of the sock, which narrows to its end
                    let half = sign * (5.5 - 2.5 * part)
                    return NSPoint(x: pole.x + along.x * part - along.y / long * half, y: top + along.y * part + along.x / long * half)
                }
                for i in 0..<5 {
                    let (a, b) = (CGFloat(i) / 5, CGFloat(i + 1) / 5), ring = NSBezierPath()
                    ring.move(to: side(a, 1))
                    [side(b, 1), side(b, -1), side(a, -1)].forEach { ring.line(to: $0) }
                    ring.close()
                    (i % 2 == 0 ? rgb(0xfab387) : rgb(0xeff1f5)).setFill()
                    ring.fill()
                }
                beside = NSPoint(x: pole.x + max(along.x, 0) + 10, y: max(top - 8, y0 + 91))
            }
            note(wind.text, beside)
        }
        if let walker = life.first(where: { ["crab", "shell", "turtle"].contains($0) }) {
            creature(walker, NSPoint(x: middle + 80, y: floor - 5), 15, mix(0xb4a6b0, 0x4a3f45, light))  // on the bottom
        }
        gull(NSPoint(x: x0 + w * 0.16, y: sand(x0 + w * 0.16)), 32, light: light)
        if life.contains("butterfly") {
            creature("butterfly", NSPoint(x: x0 + w * 0.25, y: top - 44), 14, mix(0x8a6a5a, 0xfab387, light))
        }
        if kind == "fog" {
            let clear = mix(0x9399b2, 0xe6ebf0, light).withAlphaComponent(0), thick = clear.withAlphaComponent(0.6)
            for y in [96, 138, 180] as [CGFloat] {
                NSGradient(colors: [clear, thick, clear])!.draw(in: NSRect(x: x0, y: y0 + y, width: w, height: 84), angle: 90)
            }
        }

        // over the water and the sand: they matter most while they are under the horizon
        var bodies: [(String, NSPoint, CGFloat)] = []
        if let body = scene.sun, let p = way(body, false) {
            sun(p, body.below == true)
            bodies.append((body.text ?? "", p, 18))
        }
        if let body = scene.moon, let p = way(body, true) {
            moon(body, p, 11, body.below == true ? 0.7 : 1)
            bodies.append((body.text ?? "", p, 12))
        }

        // what the picture says in numbers, each beside what it is about
        let left = x0 + pad
        if let air = scene.air {
            label(air.text, NSRect(x: left, y: y0 + 30, width: 120, height: 42), 34)
            label(air.detail, NSRect(x: left, y: y0 + 71, width: 210, height: 17), 12.5)
            taken.append(NSRect(x: left, y: y0 + 30, width: max(self.size(air.detail, 12.5).width, 80), height: 58))
        }
        func dimension(_ a: NSPoint, _ b: NSPoint) {  // a line with a tick at each end, as on a drawing
            let tick = a.y == b.y ? NSPoint(x: 0, y: 4) : NSPoint(x: 4, y: 0)
            let path = NSBezierPath()
            path.move(to: a)
            path.line(to: b)
            for end in [a, b] {
                path.move(to: NSPoint(x: end.x - tick.x, y: end.y - tick.y))
                path.line(to: NSPoint(x: end.x + tick.x, y: end.y + tick.y))
            }
            rgb(0xeff1f5, 0.85).setStroke()
            path.stroke()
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
            stem.line(to: NSPoint(x: center.x, y: center.y - r - 3.5))
            stem.move(to: NSPoint(x: center.x - 3, y: center.y - r - 3.5))
            stem.line(to: NSPoint(x: center.x + 3, y: center.y - r - 3.5))
            stem.stroke()
        }
        func dashed(_ lines: [(NSPoint, NSPoint)]) {
            let path = NSBezierPath()
            for (a, b) in lines { path.move(to: a); path.line(to: b) }
            path.setLineDash([2, 3], count: 2, phase: 0)
            rgb(0xeff1f5, 0.6).setStroke()
            path.stroke()
        }
        if let tide = scene.tide {
            // this tide's whole swing as an upright dimension line in the sand; what is left of it is an arrow from the
            // water to the end it is going to, and there stands when it gets there
            let (up, down, x) = (height(tide.to), height(tide.from), x0 + 62), goal = tide.rising ? up : down
            dashed([up, down].map { (NSPoint(x: x + 5, y: $0), NSPoint(x: max(reach($0), x + 5), y: $0)) })
            dimension(NSPoint(x: x, y: up), NSPoint(x: x, y: down))
            let tip: CGFloat = tide.rising ? 7 : -7, arrow = NSBezierPath(), head = NSBezierPath()
            if abs(goal - sea) > 7 {
                arrow.move(to: NSPoint(x: x, y: sea))
                arrow.line(to: NSPoint(x: x, y: goal + tip))
            }
            arrow.lineWidth = 3
            head.move(to: NSPoint(x: x, y: goal))
            head.line(to: NSPoint(x: x - 5, y: goal + tip))
            head.line(to: NSPoint(x: x + 5, y: goal + tip))
            head.close()
            rgb(0x89dceb).set()
            arrow.stroke()
            head.fill()
            let center = (up + down) / 2, high = min(up, center - 16), low = max(down, center + 16)  // a small tide's text spreads
            note(tide.top, NSPoint(x: x - 8, y: high - 7), right: true)
            note(tide.bottom, NSPoint(x: x - 8, y: low - 7), right: true)
            bold(tide.until, NSPoint(x: x + 12, y: (tide.rising ? high : low) - 9), 13.5)
            note(tide.togo, NSPoint(x: x + 12, y: center - 7))
            bold(tide.level, NSPoint(x: max(edge + 14, x + 19 + CGFloat(tide.togo.count) * 7), y: sea + 3), 12)
        }
        if let waves = scene.waves {  // measured where they are drawn, on the scale of the tide
            let (first, second) = (middle - length / 2, middle + length / 2), crest = surface(second), trough = surface(middle)
            let over = min(crest - 9, trough - 17)  // over small waves their height has to fit too
            if let apart = waves.length {
                dimension(NSPoint(x: first, y: over), NSPoint(x: second, y: over))
                taken.append(NSRect(x: first, y: over - 4, width: length, height: 8))
                note(apart, NSPoint(x: middle - CGFloat(apart.count) * 3.5, y: over - 17))
            }
            dashed([(NSPoint(x: first, y: crest), NSPoint(x: middle, y: crest))])
            dimension(NSPoint(x: middle, y: crest), NSPoint(x: middle, y: trough))
            note(waves.text, NSPoint(x: middle + 7, y: min((crest + trough) / 2 - 7, trough - 14)))
            if let every = waves.every, let depth = waves.depth {  // how often they come says most about how the water feels
                let x = stride(from: edge, to: x0 + w * 0.7, by: 1).first { sand($0) >= sea + asked * foot1 } ?? x0 + w * 0.7
                dimension(NSPoint(x: x, y: sea), NSPoint(x: x, y: sand(x)))
                dial(NSPoint(x: middle - 7, y: trough + 23), 10, waves.period / 20, rgb(0x89dceb))
                bold(every, NSPoint(x: middle + 9, y: trough + 10), 19)
                taken.append(NSRect(x: x - 4, y: sea, width: 8, height: sand(x) - sea))
                note(depth, NSPoint(x: x - 7, y: sand(x) - 12), right: true)
            }
        }
        if let water = scene.water_c {  // on a thermometer standing on the bottom
            let x = middle + 22, bulb = floor - 9, top = bulb - 22
            let tube = NSBezierPath(roundedRect: NSRect(x: x - 3, y: top, width: 6, height: bulb - top), xRadius: 3, yRadius: 3)
            tube.appendOval(in: NSRect(x: x - 5, y: bulb - 5, width: 10, height: 10))
            rgb(0xeff1f5, 0.9).setFill()
            tube.fill()
            let part = CGFloat(min(max(water / 32, 0.05), 1)), warm = mix(0x2f7fd0, 0xf38b5c, (water - 8) / 20)
            warm.setFill()
            NSBezierPath(ovalIn: NSRect(x: x - 3.5, y: bulb - 3.5, width: 7, height: 7)).fill()
            NSRect(x: x - 1.5, y: bulb - (bulb - top - 3) * part, width: 3, height: (bulb - top - 3) * part).fill()
            taken.append(NSRect(x: x - 5, y: top, width: 10, height: 27))
            note(String(format: "%.0f\u{b0}C", water), NSPoint(x: x + 9, y: bulb - 12))
        }
        // last, where there is room left: how long until the sun and the moon rise or set
        taken += bodies.map { NSRect(x: $0.1.x - $0.2, y: $0.1.y - $0.2, width: $0.2 * 2, height: $0.2 * 2) }
        for (text, p, r) in bodies {
            let wide = CGFloat(text.count) * 7, x = min(max(p.x - wide / 2, left), x0 + w - 8 - wide)
            let places = [NSPoint(x: x, y: p.y + r + 2), NSPoint(x: x, y: p.y - r - 16), NSPoint(x: p.x - r - 5 - wide, y: p.y - 7),
                          NSPoint(x: p.x + r + 5, y: p.y - 7), NSPoint(x: x, y: p.y + r + 18), NSPoint(x: x, y: p.y - r - 32)]
            func free(_ at: NSPoint) -> Bool {
                let box = NSRect(x: at.x, y: at.y, width: wide, height: 15)
                return rect.insetBy(dx: 6, dy: 4).contains(box) && !taken.contains { $0.intersects(box.insetBy(dx: -4, dy: 0)) }
            }
            note(text, places.first(where: free) ?? places[0])
        }
        NSGraphicsContext.restoreGraphicsState()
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
