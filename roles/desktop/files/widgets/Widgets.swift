// macOS desktop widgets: cards at the desktop's window level, under every window (AeroSpace does not manage them and
// clicks pass through). collect.py writes what they show; this only runs it and draws the file.
// Usage: desktop-widgets PYTHON collect.py CONFIG.json OUT.json
import AppKit

struct Row: Decodable { let text: String; let color: String?; let used: Double?; let target: Double? }
struct Card: Decodable { let title: String; let rows: [Row]; let wide: Bool? }
struct Clock: Decodable { let label: String; let timezone: String? }
struct Board: Decodable { let generated: Double?; let clocks: [Clock]; let cards: [Card] }
struct Config: Decodable { let bar_height: CGFloat? }

func rgb(_ hex: UInt32, _ alpha: CGFloat = 1) -> NSColor {
    NSColor(srgbRed: CGFloat(hex >> 16 & 0xff) / 255, green: CGFloat(hex >> 8 & 0xff) / 255,
            blue: CGFloat(hex & 0xff) / 255, alpha: alpha)
}
let colors = ["dim": rgb(0x9399b2), "good": rgb(0xa6e3a1), "warn": rgb(0xf9e2af), "bad": rgb(0xf38ba8),
              "big": rgb(0xcdd6f4)]
let plain = rgb(0xcdd6f4)

// Draws two columns at the screen's left edge (notifications cover its right): the clocks and short cards, then the
// "wide" cards, which share the height and say how many rows did not fit.
final class BoardView: NSView {
    var board = Board(generated: 0, clocks: [], cards: [])  // 0: nothing read yet
    let narrow: CGFloat = 420, wide: CGFloat = 840, gap: CGFloat = 14, pad: CGFloat = 14, line: CGFloat = 20
    override var isFlipped: Bool { true }

    func text(_ s: String, _ rect: NSRect, _ size: CGFloat, _ color: NSColor, bold: Bool = false) {
        let style = NSMutableParagraphStyle()
        style.lineBreakMode = .byTruncatingTail
        let font = NSFont.monospacedDigitSystemFont(ofSize: size, weight: bold ? .semibold : .regular)
        (s as NSString).draw(in: rect, withAttributes: [.font: font, .foregroundColor: color, .paragraphStyle: style])
    }

    func height(_ row: Row) -> CGFloat { (row.color == "big" ? 40 : line) + (row.used == nil ? 0 : 10) }

    func height(_ card: Card) -> CGFloat { card.rows.reduce(pad * 2 + 24) { $0 + height($1) } }

    // the card with the rows that fit in h, the last line counting the others
    func cut(_ card: Card, to h: CGFloat) -> Card {
        if height(card) <= h { return card }
        var used = pad * 2 + 24 + line
        let rows = Array(card.rows.prefix { used += height($0); return used <= h })
        let more = Row(text: "and \(card.rows.count - rows.count) more", color: "dim", used: nil, target: nil)
        return Card(title: card.title, rows: rows + [more], wide: card.wide)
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
            short.insert(Card(title: "Not updated", rows: [Row(text: "\(since): see the log", color: "bad",
                                                               used: nil, target: nil)], wide: nil), at: 0)
        }
        func show(_ card: Card, _ rect: NSRect) {
            let width = rect.width
            panel(rect)
            text(card.title, NSRect(x: rect.minX + pad, y: rect.minY + pad, width: width - pad * 2, height: 20), 14,
                 rgb(0x89b4fa), bold: true)
            var top = rect.minY + pad + 24
            for row in card.rows {
                let big = row.color == "big"
                text(row.text, NSRect(x: rect.minX + pad, y: top, width: width - pad * 2, height: big ? 38 : line),
                     big ? 28 : 13, row.color.flatMap { colors[$0] } ?? plain)
                top += big ? 40 : line
                if let used = row.used {  // a meter: the part used, and a tick where an even spend would be
                    let full = NSRect(x: rect.minX + pad, y: top + 1, width: width - pad * 2, height: 5)
                    rgb(0x45475a).setFill()
                    NSBezierPath(roundedRect: full, xRadius: 2, yRadius: 2).fill()
                    (row.color.flatMap { colors[$0] } ?? colors["good"]!).setFill()
                    var part = full
                    part.size.width *= CGFloat(min(max(used, 0), 1))
                    NSBezierPath(roundedRect: part, xRadius: 2, yRadius: 2).fill()
                    if let target = row.target {
                        plain.setFill()
                        NSRect(x: full.minX + full.width * CGFloat(min(max(target, 0), 1)) - 1, y: top - 1, width: 2,
                               height: 9).fill()
                    }
                    top += 10
                }
            }
        }
        for card in short { show(card, place(gap, narrow, height(card))) }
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
