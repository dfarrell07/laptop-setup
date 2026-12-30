// Today's and tomorrow's events for the desktop widgets' Calendar card (desktop_widgets_calendar). An app of its own,
// started with open(1), so that macOS grants calendar access to it alone: not to the widgets, Python or a terminal.
// Usage: desktop-calendar events|request OUT.json
// "events" never asks for access, it only reads what was granted. "request" asks, which shows the macOS prompt: the
// owner's `make calendar-access`, nothing else.
import EventKit
import Foundation

let arguments = Array(CommandLine.arguments.dropFirst())
guard arguments.count == 2, ["events", "request"].contains(arguments[0]) else {
    FileHandle.standardError.write("usage: desktop-calendar events|request OUT.json\n".data(using: .utf8)!)
    exit(2)
}
let store = EKEventStore()

func access() -> String {
    switch EKEventStore.authorizationStatus(for: .event) {
    case .fullAccess: return "full"
    case .writeOnly: return "writeOnly"
    case .denied: return "denied"
    case .restricted: return "restricted"
    default: return "notDetermined"
    }
}

// Only what the card draws: no notes, places, people or calendar names
func events() -> [[String: Any]] {
    let calendar = Calendar.current, today = calendar.startOfDay(for: Date())
    guard let end = calendar.date(byAdding: .day, value: 2, to: today) else { return [] }
    return store.events(matching: store.predicateForEvents(withStart: today, end: end, calendars: nil))
        .filter { event in
            event.status != .canceled
                && !(event.attendees ?? []).contains { $0.isCurrentUser && $0.participantStatus == .declined }
        }
        .map { ["title": $0.title ?? "", "start": $0.startDate.timeIntervalSince1970,
                "end": $0.endDate.timeIntervalSince1970, "allDay": $0.isAllDay] }
}

func answer() -> Never {
    let state = access()
    let found: [String: Any] = ["access": state, "events": state == "full" && arguments[0] == "events" ? events() : []]
    do {
        let out = URL(fileURLWithPath: arguments[1])
        try JSONSerialization.data(withJSONObject: found, options: .sortedKeys).write(to: out, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: out.path)
    } catch {
        FileHandle.standardError.write("desktop-calendar: \(error.localizedDescription)\n".data(using: .utf8)!)
        exit(1)
    }
    exit(0)
}

if arguments[0] == "events" { alarm(15) }  // open(1) does not stop a hung app
if arguments[0] == "request" {
    let asked = DispatchSemaphore(value: 0)
    store.requestFullAccessToEvents { _, _ in asked.signal() }
    _ = asked.wait(timeout: .now() + 300)  // a prompt nobody answers
}
answer()
