// macOS desktop widgets: cards at the desktop's window level, under every window (AeroSpace does not manage them and
// clicks pass through). collect.py writes what they show; this only runs it and draws the file.
// Usage: desktop-widgets PYTHON collect.py CONFIG.json OUT.json
import AppKit

struct Mark: Decodable { let at: Double; let value: Double; let text: String; let detail: String?; let icon: String? }
struct Chart: Decodable {
    let kind: String; let start: Double; let end: Double; let low: Double; let high: Double
    let points: [[Double]]; let marks: [Mark]
}
struct Range: Decodable { let low: Double; let high: Double; let min: Double; let max: Double }
struct Row: Decodable {
    let text: String
    var detail: String?, color: String?, icon: String?, left: Double?, target: Double?, range: Range?, chart: Chart?
    var lead: String?, name: String?, gap: Double?, hidden: Int?  // a list row; hidden: what a "+N more" row stands for
}
struct Card: Decodable { let title: String; let rows: [Row]; let wide: Bool?; var detail: String? }
struct Clock: Decodable { let label: String; let timezone: String? }
struct Board: Decodable { let generated: Double?; let clocks: [Clock]; let cards: [Card] }
struct Config: Decodable { let bar_height: CGFloat? }

func rgb(_ hex: UInt32, _ alpha: CGFloat = 1) -> NSColor {
    NSColor(srgbRed: CGFloat(hex >> 16 & 0xff) / 255, green: CGFloat(hex >> 8 & 0xff) / 255,
            blue: CGFloat(hex & 0xff) / 255, alpha: alpha)
}
let colors = ["dim": rgb(0x9399b2), "good": rgb(0xa6e3a1), "warn": rgb(0xf9e2af), "bad": rgb(0xf38ba8),
              "big": rgb(0xcdd6f4)]
let plain = rgb(0xcdd6f4), dim = rgb(0x9399b2), track = rgb(0x45475a)
// what a temperature looks like, from 20 °F to 100 °F
let heat = NSGradient(colors: [0x89b4fa, 0x74c7ec, 0x94e2d5, 0xa6e3a1, 0xf9e2af, 0xfab387, 0xf38ba8].map { rgb($0) })!
func warmth(_ degrees: Double) -> NSColor {
    heat.interpolatedColor(atLocation: CGFloat(min(max((degrees - 20) / 80, 0), 1)))
}

// Draws two columns at the screen's left edge (notifications cover its right): the clocks and short cards, then the
// "wide" cards, which share the height and say how many rows did not fit.
final class BoardView: NSView {
    var board = Board(generated: 0, clocks: [], cards: [])  // 0: nothing read yet
    let narrow: CGFloat = 420, wide: CGFloat = 840, gap: CGFloat = 14, pad: CGFloat = 14, line: CGFloat = 20
    override var isFlipped: Bool { true }

    func text(_ s: String, _ rect: NSRect, _ size: CGFloat, _ color: NSColor, bold: Bool = false,
              align: NSTextAlignment = .left, mono: Bool = false) {
        let style = NSMutableParagraphStyle()
        style.alignment = align
        style.lineBreakMode = .byTruncatingTail
        let font = mono ? NSFont(name: "DejaVuSansMono", size: size) ?? .monospacedSystemFont(ofSize: size, weight: .regular)
            : .monospacedDigitSystemFont(ofSize: size, weight: bold ? .semibold : .regular)
        (s as NSString).draw(in: rect, withAttributes: [.font: font, .foregroundColor: color, .paragraphStyle: style])
    }

    func height(_ row: Row) -> CGFloat {
        if row.name != nil { return 22 + CGFloat(row.gap ?? 0) }
        if let chart = row.chart { return chart.kind == "sea" ? 142 : 126 }
        return row.color == "big" ? 66 : row.left != nil ? 42 : row.range != nil ? 27 : line
    }

    // an SF Symbol centered in rect, in its own colors, or in ours when it has none (it would be black)
    func icon(_ name: String, _ rect: NSRect, _ size: CGFloat) {
        let ours = ["moon.stars.fill": [rgb(0xf9e2af), plain], "sailboat.fill": [rgb(0xfab387), rgb(0x89dceb)],
                    "lock.fill": [dim], "key.fill": [dim], "globe": [dim], "hand.raised.fill": [dim],
                    "arrow.triangle.pull": [dim]][name]
        let style = NSImage.SymbolConfiguration(pointSize: size, weight: .regular)
            .applying(ours.map { .init(paletteColors: $0) } ?? .preferringMulticolor())
        guard let image = NSImage(systemSymbolName: name, accessibilityDescription: nil)?.withSymbolConfiguration(style)
        else { return }
        let at = NSRect(x: rect.midX - image.size.width / 2, y: rect.midY - image.size.height / 2,
                        width: image.size.width, height: image.size.height)
        image.draw(in: at, from: .zero, operation: .sourceOver, fraction: 1, respectFlipped: true, hints: nil)
    }

    func bar(_ rect: NSRect) -> NSBezierPath {
        NSBezierPath(roundedRect: rect, xRadius: rect.height / 2, yRadius: rect.height / 2)
    }

    // The points as a line in plot (the lowest value at its bottom), with a mark's text at each marked one: "sea" fills
    // the water below it, with a boat where it is now, "heat" colors it by temperature under the marks' icons.
    func draw(_ chart: Chart, _ rect: NSRect) {
        let sea = chart.kind == "sea"
        let plot = sea ? NSRect(x: rect.minX, y: rect.minY + 26, width: rect.width, height: rect.height - 26 - 40)
            : NSRect(x: rect.minX + 12, y: rect.minY + 50, width: rect.width - 24, height: rect.height - 50 - 24)
        func at(_ time: Double, _ value: Double) -> NSPoint {
            let up = chart.high > chart.low ? (value - chart.low) / (chart.high - chart.low) : 0.5
            return NSPoint(x: plot.minX + plot.width * CGFloat((time - chart.start) / (chart.end - chart.start)),
                           y: plot.maxY - plot.height * CGFloat(up))
        }
        let line = chart.points.map { at($0[0], $0[1]) }
        let now = Date().timeIntervalSince1970
        if let first = line.first, let last = line.last, line.count > 1 {
            let curve = NSBezierPath()
            curve.lineWidth = 2.5
            curve.lineJoinStyle = .round
            curve.move(to: first)
            line.dropFirst().forEach { curve.line(to: $0) }
            let under = curve.copy() as! NSBezierPath
            under.line(to: NSPoint(x: last.x, y: sea ? rect.maxY : plot.maxY + 6))
            under.line(to: NSPoint(x: first.x, y: sea ? rect.maxY : plot.maxY + 6))
            NSGraphicsContext.saveGraphicsState()
            if sea { NSBezierPath(roundedRect: rect, xRadius: 8, yRadius: 8).addClip() }
            let shades = sea ? [rgb(0x74c7ec, 0.75), rgb(0x1e66f5, 0.45)] : [rgb(0xcdd6f4, 0.14), rgb(0xcdd6f4, 0)]
            NSGradient(colors: shades)!.draw(in: under, angle: 90)
            if sea {
                rgb(0x89dceb).setStroke()
                curve.stroke()
            } else {
                for (i, (a, b)) in zip(line, line.dropFirst()).enumerated() {
                    let piece = NSBezierPath()
                    piece.lineWidth = 3
                    piece.lineCapStyle = .round
                    piece.move(to: a)
                    piece.line(to: b)
                    warmth((chart.points[i][1] + chart.points[i + 1][1]) / 2).setStroke()
                    piece.stroke()
                }
            }
            NSGraphicsContext.restoreGraphicsState()
            if sea, let i = chart.points.indices.dropLast().first(where: {
                chart.points[$0][0] <= now && now < chart.points[$0 + 1][0] }) {
                let (a, b) = (chart.points[i], chart.points[i + 1])
                let here = at(now, a[1] + (b[1] - a[1]) * (now - a[0]) / (b[0] - a[0]))
                icon("sailboat.fill", NSRect(x: min(max(here.x, rect.minX + 11), rect.maxX - 11) - 11, y: here.y - 20,
                                             width: 22, height: 22), 18)
            }
        }
        for mark in chart.marks {
            let point = at(mark.at, mark.value)
            let slot = NSRect(x: min(max(point.x - 24, rect.minX - (sea ? 0 : 12)), rect.maxX - (sea ? 48 : 36)), y: 0,
                              width: 48, height: 15)
            plain.setFill()
            if sea { NSBezierPath(ovalIn: NSRect(x: point.x - 3, y: point.y - 3, width: 6, height: 6)).fill() }
            if let name = mark.icon { icon(name, slot.offsetBy(dx: 0, dy: rect.minY + 7), 15) }
            text(mark.text, slot.offsetBy(dx: 0, dy: sea ? point.y + 9 : point.y - 20), 12, plain, bold: true,
                 align: .center)
            if let detail = mark.detail {
                text(detail, slot.offsetBy(dx: 0, dy: sea ? point.y + 23 : rect.maxY - 17), 11, sea ? plain : dim,
                     align: .center)
            }
        }
    }

    func draw(_ row: Row, _ rect: NSRect) {
        let color = row.color.flatMap { colors[$0] } ?? plain
        let detail = row.detail ?? ""
        if let name = row.name {  // a list: what it is under (once per group), its name, a few words
            let y = rect.minY + CGFloat(row.gap ?? 0)
            if let symbol = row.icon { icon(symbol, NSRect(x: rect.minX, y: y + 1, width: 16, height: 16), 11) }
            let inset: CGFloat = row.icon == nil ? 0 : 24
            text(row.lead ?? "", NSRect(x: rect.minX + inset, y: y, width: 136 - inset, height: 18), 13,
                 row.icon == nil ? dim : plain)
            text(name, NSRect(x: rect.minX + 144, y: y + 1, width: 208, height: 18), 12, color, mono: true)
            text(row.text, NSRect(x: rect.minX + 364, y: y, width: rect.width - 364, height: 18), 13, dim)
        } else if row.color == "big" {  // the weather now
            if let name = row.icon { icon(name, NSRect(x: rect.minX, y: rect.minY, width: 64, height: 56), 42) }
            let left = rect.minX + (row.icon == nil ? 0 : 78)
            text(row.text, NSRect(x: left, y: rect.minY, width: rect.maxX - left, height: 38), 30, color)
            text(detail, NSRect(x: left, y: rect.minY + 37, width: rect.maxX - left, height: 18), 13, dim)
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
            text(row.text, NSRect(x: rect.minX, y: rect.minY, width: rect.width - taken, height: line), size, color,
                 bold: row.left != nil || row.chart != nil)
            text(detail, NSRect(x: rect.minX, y: rect.minY, width: rect.width, height: line), 13,
                 row.color == nil ? dim : color, align: .right)
        }
        if let chart = row.chart {
            let top: CGFloat = chart.kind == "sea" ? 22 : 0
            draw(chart, NSRect(x: rect.minX, y: rect.minY + top, width: rect.width, height: rect.height - top - 8))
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

    func height(_ card: Card) -> CGFloat { card.rows.reduce(pad * 2 + 24) { $0 + height($1) } }

    // the card with the rows that fit in h, the last line counting the others
    func cut(_ card: Card, to h: CGFloat) -> Card {
        if height(card) <= h { return card }
        var used = pad * 2 + 24 + line
        let rows = Array(card.rows.prefix { used += height($0); return used <= h })
        let others = card.rows.dropFirst(rows.count).reduce(0) { $0 + ($1.hidden ?? 1) }
        let more = Row(text: "and \(others) more", color: "dim")
        return Card(title: card.title, rows: rows + [more], wide: card.wide, detail: card.detail)
    }

    func panel(_ rect: NSRect) {
        rgb(0x1e1e2e, 0.82).setFill()
        NSBezierPath(roundedRect: rect, xRadius: 12, yRadius: 12).fill()
    }

    override func draw(_ dirty: NSRect) {
        var y = gap
        func place(_ x: CGFloat, _ width: CGFloat, _ h: CGFloat) -> NSRect {
            let rect = NSRect(x: x, y: y, width: width, height: h)
            y += h + gap
            return rect
        }
        if !board.clocks.isEmpty {
            let rect = place(gap, narrow, 86)
            panel(rect)
            let slot = (narrow - pad * 2) / CGFloat(board.clocks.count)
            let format = DateFormatter()
            format.locale = Locale(identifier: "en_US_POSIX")
            for (i, clock) in board.clocks.enumerated() {
                let zone = clock.timezone.flatMap { $0.isEmpty ? nil : $0 }
                let known = zone.flatMap { TimeZone(identifier: $0) }
                format.timeZone = known ?? .current
                let left = rect.minX + pad + slot * CGFloat(i)
                format.dateFormat = "HH:mm"
                // a mistyped zone shows no time, not this machine's under its label
                text(zone != nil && known == nil ? "--:--" : format.string(from: Date()),
                     NSRect(x: left, y: rect.minY + 12, width: slot, height: 40), 32, plain)
                format.dateFormat = "EEE d"
                text("\(clock.label)  \(format.string(from: Date()))",
                     NSRect(x: left, y: rect.minY + 54, width: slot, height: 18), 12, colors["dim"]!)
            }
        }
        var short = board.cards.filter { $0.wide != true }
        let long = board.cards.filter { $0.wide == true }
        if let at = board.generated, Date().timeIntervalSince1970 - at > 300 {  // never old cards as current ones
            let format = DateFormatter()
            format.dateFormat = "EEE HH:mm"
            let since = at == 0 ? "nothing read yet" : "since \(format.string(from: Date(timeIntervalSince1970: at)))"
            short.insert(Card(title: "Not updated", rows: [Row(text: "\(since): see the log", color: "bad")],
                              wide: nil), at: 0)
        }
        func show(_ card: Card, _ rect: NSRect) {
            let width = rect.width
            panel(rect)
            text(card.title, NSRect(x: rect.minX + pad, y: rect.minY + pad, width: width - pad * 2, height: 20), 14,
                 rgb(0x89b4fa), bold: true)
            text(card.detail ?? "", NSRect(x: rect.minX + pad, y: rect.minY + pad, width: width - pad * 2, height: 20),
                 13, dim, align: .right)
            var top = rect.minY + pad + 24
            for row in card.rows {
                draw(row, NSRect(x: rect.minX + pad, y: top, width: width - pad * 2, height: height(row)))
                top += height(row)
            }
        }
        for card in short {
            let fitted = cut(card, to: bounds.height - y - gap)
            show(fitted, place(gap, narrow, height(fitted)))
        }
        y = gap
        for (i, card) in long.enumerated() {  // each may take what the later ones leave of an even share
            let room = bounds.height - y - gap, share = room / CGFloat(long.count - i)
            let later = long.dropFirst(i + 1).reduce(0) { $0 + min(height($1), share) + gap }
            let fitted = cut(card, to: min(height(card), room - later))
            show(fitted, place(gap * 2 + narrow, wide, height(fitted)))
        }
    }
}

let arguments = Array(CommandLine.arguments.dropFirst())
guard arguments.count == 4 else {
    FileHandle.standardError.write("usage: desktop-widgets PYTHON collect.py CONFIG.json OUT.json\n".data(using: .utf8)!)
    exit(2)
}
let app = NSApplication.shared
app.setActivationPolicy(.accessory)  // no Dock icon, no menu bar
var windows: [NSWindow] = []
let view = BoardView()
// our bar lies over the top of the screen: macOS does not count it out of the visible area
let barHeight = FileManager.default.contents(atPath: arguments[2])
    .flatMap { try? JSONDecoder().decode(Config.self, from: $0) }?.bar_height ?? 0

// One window over the main screen's visible area below the bar, remade when the displays change
func layout() {
    windows.forEach { $0.orderOut(nil) }
    windows = []
    guard let screen = NSScreen.screens.first else { return }
    var area = screen.visibleFrame
    area.size.height = min(area.maxY, screen.frame.maxY - barHeight) - area.minY
    let window = NSWindow(contentRect: area, styleMask: .borderless, backing: .buffered, defer: false)
    window.level = NSWindow.Level(rawValue: Int(CGWindowLevelForKey(.desktopIconWindow)) + 1)
    window.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle]
    window.backgroundColor = .clear
    window.isOpaque = false
    window.hasShadow = false
    window.ignoresMouseEvents = true
    window.contentView = view
    window.orderFront(nil)
    windows = [window]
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
    try? process.run()
    collector = process
}

layout()
reload()
collect()
NotificationCenter.default.addObserver(forName: NSApplication.didChangeScreenParametersNotification, object: nil,
                                       queue: .main) { _ in layout() }
Timer.scheduledTimer(withTimeInterval: 60, repeats: true) { _ in collect() }
Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { _ in view.needsDisplay = true }  // the clocks
app.run()
