import CoreGraphics
import Foundation

/// What the client remembers about an element when it lists it in an
/// `ax.elements` table, and reads again right before acting on it. Pure
/// value, so the stale check is testable without the Accessibility API.
public struct ElementSnapshot: Equatable, Sendable {
    public var role: String
    /// Title, description, placeholder and identifier: what the element is
    /// called. Its value (typed text, a label's text) is not part of it, so
    /// typing into a field does not make the field stale.
    public var name: String
    /// Frame in Quartz global points: x, y, w, h.
    public var frame: [Double]
    public var enabled: Bool
    public var pid: Int32

    public init(role: String, name: String, frame: [Double], enabled: Bool, pid: Int32) {
        self.role = role
        self.name = name
        self.frame = frame
        self.enabled = enabled
        self.pid = pid
    }

    public var center: (x: Double, y: Double)? {
        guard frame.count == 4 else { return nil }
        return (frame[0] + frame[2] / 2, frame[1] + frame[3] / 2)
    }
}

/// Whole-screen tables (no target app): only what is not under another
/// app's window, so the brain never takes a covered element for what a
/// click there reaches. Pure, testable without the window server.
public enum ScreenTableFilter {
    /// One on-screen window that can be over an element, front to back:
    /// normal windows (layer 0) and those above them (floating panels,
    /// modal and system prompts, other apps' menus), but not the Dock, the
    /// menu bar or its status items (`passThrough`).
    public struct Window: Sendable {
        public var pid: Int32
        public var rect: CGRect
        public var layer: Int
        public init(pid: Int32, rect: CGRect, layer: Int = 0) {
            self.pid = pid
            self.rect = rect
            self.layer = layer
        }
    }

    /// Window levels that never take an element's place in a table: the
    /// Dock (20), the menu bar (24) and its status items (25). The app's
    /// own menu bar items sit under them. Every other level above normal
    /// counts, so a system prompt over an app hides the app's elements there.
    public static let passThrough: Set<Int> = [20, 24, 25]

    /// A window from the window list that can cover an element: on a level
    /// at or above normal, not `passThrough`, and drawn (alpha above 0).
    public static func covers(layer: Int, alpha: Double) -> Bool {
        layer >= 0 && !passThrough.contains(layer) && alpha > 0
    }

    /// No window of another app in front of the element's own window (the
    /// first of `pid`'s windows under its centre; every window when none
    /// is) overlaps any part of its frame. A wide row half under a prompt is
    /// covered as a whole: a click on the prompt part must never be named by
    /// the row. Elements of an open menu or popover are kept over another
    /// app's normal window (they draw above it), not under a window above
    /// normal level (a floating panel or a system prompt). No frame: covered.
    public static func uncovered(_ snap: ElementSnapshot, layer: String?, pid: Int32, windows: [Window]) -> Bool {
        guard let c = snap.center else { return false }
        let rect = CGRect(x: snap.frame[0], y: snap.frame[1], width: snap.frame[2], height: snap.frame[3])
        let centre = CGPoint(x: c.x, y: c.y)
        let menu = layer == "menu" || layer == "popover"
        let own = windows.firstIndex { $0.pid == pid && $0.rect.contains(centre) } ?? windows.endIndex
        for w in windows[..<own] where w.pid != pid && !(menu && w.layer == 0) {
            let overlap = w.rect.intersection(rect)
            if !overlap.isNull && overlap.width > 0 && overlap.height > 0 { return false }
        }
        return true
    }
}

public enum ElementCheck {
    /// Frames may differ by this much (points) from rounding alone.
    public static let tolerance = 1.0

    /// nil when `now` is still the element the table listed; otherwise why
    /// not (the client reports any of these as `stale_target`).
    public static func changed(_ then: ElementSnapshot, _ now: ElementSnapshot?) -> String? {
        guard let now else { return "element gone" }
        if now.pid != then.pid { return "element in another process" }
        if now.role != then.role { return "role changed" }
        if now.name != then.name { return "label changed" }
        guard now.frame.count == 4, then.frame.count == 4 else { return "frame unknown" }
        for i in 0..<4 where abs(now.frame[i] - then.frame[i]) > tolerance { return "frame changed" }
        return nil
    }
}

/// One listed element: what goes on the wire, plus the client's handle and
/// snapshot for the re-check.
public struct ElementEntry<Ref> {
    public var info: AXElementInfo
    public var actionable: Bool
    public var snapshot: ElementSnapshot
    public var ref: Ref

    public init(info: AXElementInfo, actionable: Bool, snapshot: ElementSnapshot, ref: Ref) {
        self.info = info
        self.actionable = actionable
        self.snapshot = snapshot
        self.ref = ref
    }
}

public enum ElementOrdering {
    public static let defaultLimit = 150

    /// What sits in an open menu, popover, sheet or dialog first (`layer`):
    /// it is on top, and a cap must never cut it for controls behind it.
    /// Then, within each, visible and actionable first (enabled controls,
    /// then disabled ones, then text and images), each group in reading
    /// order; capped at `limit` and numbered from 1. Returns the entries and
    /// whether any were cut.
    public static func numbered<Ref>(_ items: [ElementEntry<Ref>], limit: Int = defaultLimit) -> ([ElementEntry<Ref>], Bool) {
        func group(_ e: ElementEntry<Ref>) -> Int {
            (e.info.layer == nil ? 3 : 0) + (e.actionable ? (e.snapshot.enabled ? 0 : 1) : 2)
        }
        let sorted = items.enumerated().sorted { a, b in
            let ka = (group(a.element), a.element.info.y / 8, a.element.info.x, a.offset)
            let kb = (group(b.element), b.element.info.y / 8, b.element.info.x, b.offset)
            return ka < kb
        }.map(\.element)
        var out = Array(sorted.prefix(max(0, limit)))
        for i in out.indices {
            out[i].info.n = i + 1
            out[i].info.enabled = out[i].snapshot.enabled ? nil : false
        }
        return (out, items.count > out.count)
    }

    /// Same elements, same names, same rects: the brain's table still holds.
    public static func sameTable<Ref>(_ a: [ElementEntry<Ref>], _ b: [ElementEntry<Ref>]) -> Bool {
        a.count == b.count && zip(a, b).allSatisfy { $0.info == $1.info }
    }
}

/// The client's last few tables, so a command written against a table the
/// brain showed a moment ago still resolves (and is then re-checked).
public struct ElementTableStore<Ref> {
    public var capacity: Int
    public private(set) var order: [String] = []
    var tables: [String: [Int: ElementEntry<Ref>]] = [:]
    var counter = 0

    public init(capacity: Int = 8) { self.capacity = capacity }

    /// Store a numbered table; returns its id.
    public mutating func add(_ entries: [ElementEntry<Ref>]) -> String {
        counter += 1
        let id = "e\(counter)"
        var byN: [Int: ElementEntry<Ref>] = [:]
        for e in entries { if let n = e.info.n { byN[n] = e } }
        tables[id] = byN
        order.append(id)
        while order.count > capacity { tables[order.removeFirst()] = nil }
        return id
    }

    public var latest: String? { order.last }

    public func lookup(table: String, n: Int) -> ElementEntry<Ref>? { tables[table]?[n] }

    public mutating func removeAll() {
        tables.removeAll()
        order.removeAll()
    }
}
