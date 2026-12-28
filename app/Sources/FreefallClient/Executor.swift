import AppKit
import ApplicationServices
import Foundation
import FreefallCore

/// What happened when one command ran.
public struct ExecOutcome: Sendable {
    public var ok: Bool
    public var error: String?
    /// How it was done: "ax-press", "ax-focus", "ax-insert", "ax-value", "ax-confirm", "pid-events",
    /// "ax-scroll", "hid-events", "dry-run", "virtual", "noop".
    public var via: String
    /// Session-clock time when the OS event (or AX call) was issued.
    public var postedAt: Double?
    /// AX read-back and other facts for `computer.command.results.observed`.
    public var observed: [String: String]
    /// The OS events this command maps to (always filled, also in dry-run).
    public var planned: [OSEvent]
    /// Global point the companion should fly to, if any.
    public var cursor: CGPoint?
    /// For the user only (client log, pill), never sent to the brain: may
    /// name other apps, e.g. "Blocked by Slack".
    public var localNote: LogLine?
    /// `point #N`: the element's frame now (global points), for the overlay.
    /// Local only, never sent.
    public var area: CGRect?

    public init(ok: Bool, error: String? = nil, via: String, postedAt: Double? = nil, observed: [String: String] = [:],
                planned: [OSEvent] = [], cursor: CGPoint? = nil)
    {
        self.ok = ok
        self.error = error
        self.via = via
        self.postedAt = postedAt
        self.observed = observed
        self.planned = planned
        self.cursor = cursor
    }

    public var observedJSON: JSONValue {
        var o: [String: JSONValue] = ["via": .string(via)]
        for (k, v) in observed { o[k] = .string(v) }
        return .object(o)
    }
}

/// Runs parsed commands in one of three modes.
///
/// * dry-run: plans OS events, posts nothing.
/// * background: AX first (press, focus, insert text, confirm), else
///   `CGEventPostToPid` to the target app; the real pointer never moves.
/// * drive: real `CGEventPost` to the HID stream (moves the pointer).
///
/// Tracks held keys and buttons and releases them on stop, NACK or crash.
/// Every posted event carries `Freefall.eventTag`.
public final class Executor {
    public var mode: InputMode
    /// App name or bundle id to aim background input at; nil = the app under the point.
    public var targetApp: String?
    public let poster: EventPoster
    public let clock: SessionClock
    public private(set) var held = HeldState()
    /// Where the last posted pointer event went, and where the held mouse
    /// button went down (global points). A stop lets go there, not over
    /// whatever the pointer was dragged onto.
    var lastPoint: CGPoint?
    public private(set) var pressedAt: CGPoint?
    /// Our own pid, never targeted.
    let ownPID = ProcessInfo.processInfo.processIdentifier
    /// Where the last pid-targeted command went (keyboard follows the last click).
    public internal(set) var lastPID: pid_t?
    /// Background mode tries AX before events. Off = always CGEventPostToPid.
    public var preferAX = true
    /// OS events actually posted (not planned), for proofs and tests.
    public private(set) var postedCount = 0
    /// Element focused by the last background click, used by `type`.
    var lastFocused: AXNode?
    /// Only the next command can use a verified background Cmd+A.
    private(set) var selectedAll: SelectedAll?
    /// Drive mode with a target app refuses clicks that would land on another
    /// app's window. Sessions set this from the capture mode: on in Private
    /// mode, off when the whole screen is shared (the agent may act on any window).
    public var restrictClicksToTarget = true
    /// Drive mode with a target app: every on-screen window that can take the
    /// click now, front to back, marked when the target owns it; nil when the
    /// target is not running. Replaceable in tests.
    public lazy var windowStack: () -> [StackedWindow]? = { [unowned self] in
        guard let name = self.targetApp, let pid = Apps.find(name)?.processIdentifier else { return nil }
        guard let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return []
        }
        let own = OwnWindows.snapshot()
        var dock: (pid: pid_t, displays: [CGRect], bar: [CGRect]?)?
        if let dockPID = DockProcess.pid() {
            let displays = Displays.all().map { d in CGRect(x: d.x, y: d.y, width: d.widthPt, height: d.heightPt) }
            dock = (dockPID, displays, DockProcess.bar(pid: dockPID).flatMap { DockProcess.band($0, displays: displays) })
        }
        return Self.clickStack(info, target: pid, own: self.ownPID, ownClickThrough: own.clickThrough, ownTakingClicks: own.takingClicks,
                               pointer: self.pointerLocation(), dock: dock)
    }

    /// The windows a HID click can land on, front to back, from
    /// CGWindowListCopyWindowInfo rows (already front to back, all layers):
    /// floating panels, banners, the Dock, menus and popovers count like any
    /// window, so another app's on top of the target blocks the point. Rows
    /// with alpha 0 are dropped, and so is the mouse pointer: macOS 27 lists
    /// it as a pointer-sized Window Server window, which would block every
    /// click where the pointer already is. A row counts as the pointer only
    /// when it is at the cursor level, owned by the real WindowServer process
    /// (`windowServer`, by pid: any app may name its process "Window
    /// Server"), at most `pointerMaxSide` on each side, and contains
    /// `pointer` (Quartz global points); with no pointer or no WindowServer
    /// pid, no row is dropped as the pointer. Freefall's own windows are dropped only when
    /// they ignore mouse events (`ownClickThrough`, by window number), and
    /// the parts of those that still take clicks (`ownTakingClicks`, Quartz
    /// global points) go on top as blocking.
    ///
    /// The Dock keeps a window at the Dock level that covers a whole display
    /// (macOS 26 and 27, public #2693): a real click goes through it, so it
    /// would refuse every click. That row of the real Dock process (`dock`,
    /// by pid) is replaced by the Dock's visible bar (`bar`, from
    /// Accessibility), which still blocks. When the bar could not be read
    /// (nil), the row stays and blocks, as before.
    static func clickStack(_ info: [[String: Any]], target pid: pid_t, own: pid_t,
                           ownClickThrough: Set<Int>, ownTakingClicks: [CGRect],
                           pointer: (x: Double, y: Double)? = nil,
                           windowServer: pid_t? = WindowServerProcess.pid,
                           dock: (pid: pid_t, displays: [CGRect], bar: [CGRect]?)? = nil) -> [StackedWindow] {
        var out = ownTakingClicks.map {
            StackedWindow(x: Double($0.minX), y: Double($0.minY), w: Double($0.width), h: Double($0.height), isTarget: false, owner: "Freefall")
        }
        for w in info {
            guard let b = w[kCGWindowBounds as String] as? [String: CGFloat] else { continue }
            if let a = (w[kCGWindowAlpha as String] as? NSNumber)?.doubleValue, a <= 0 { continue }
            let owner = (w[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value
            if let dock, let bar = dock.bar, owner == dock.pid,
               (w[kCGWindowLayer as String] as? NSNumber)?.int32Value == CGWindowLevelForKey(.dockWindow),
               let x = b["X"], let y = b["Y"], let bw = b["Width"], let bh = b["Height"],
               dock.displays.contains(where: { Self.covers(CGRect(x: x, y: y, width: bw, height: bh), $0) }) {
                out += bar.map {
                    StackedWindow(x: Double($0.minX), y: Double($0.minY), w: Double($0.width), h: Double($0.height), isTarget: false,
                                  owner: w[kCGWindowOwnerName as String] as? String)
                }
                continue
            }
            if let pointer, let windowServer, owner == windowServer,
               (w[kCGWindowLayer as String] as? NSNumber)?.int32Value == CGWindowLevelForKey(.cursorWindow),
               let x = b["X"], let y = b["Y"], let bw = b["Width"], let bh = b["Height"],
               bw <= pointerMaxSide, bh <= pointerMaxSide,
               CGRect(x: x, y: y, width: bw, height: bh).insetBy(dx: -0.5, dy: -0.5)
                   .contains(CGPoint(x: pointer.x, y: pointer.y)) { continue }
            if owner == own, let n = (w[kCGWindowNumber as String] as? NSNumber)?.intValue, ownClickThrough.contains(n) { continue }
            out.append(StackedWindow(x: Double(b["X"] ?? 0), y: Double(b["Y"] ?? 0), w: Double(b["Width"] ?? 0), h: Double(b["Height"] ?? 0),
                                     isTarget: owner == pid && owner != own, owner: w[kCGWindowOwnerName as String] as? String))
        }
        return out
    }
    /// Drive: why these HID events would reach Freefall's own windows, or nil.
    /// A press, drag, scroll or release at a point where Freefall's window is
    /// the frontmost one there (its click-through overlay does not count, its
    /// pill does), or a key while Freefall is the app in front (unless keys go
    /// to a pid). Releasing held keys is never refused.
    func ownWindowRefusal(_ planned: [OSEvent], keysToPID: Bool) -> String? {
        for e in planned {
            switch e.kind {
            case .mouseDown, .mouseDrag, .scroll:
                // No point: it lands where the real pointer is (`hold mouse`).
                let at = e.x.flatMap { x in e.y.map { CGPoint(x: x, y: $0) } }
                    ?? { let p = pointerLocation(); return CGPoint(x: p.x, y: p.y) }()
                if ownWindowAt(at) { return Self.ownWindowPoint }
            case .mouseUp:
                // A release without a point (`release mouse`) always goes through.
                if let x = e.x, let y = e.y, ownWindowAt(CGPoint(x: x, y: y)) { return Self.ownWindowPoint }
            case .keyDown, .unicode:
                if !keysToPID, frontmostPID() == ownPID { return Self.ownWindowKeys }
                if !keysToPID, commandBoxHasKeyboard() { return Self.ownBoxKeys }
            default:
                break
            }
        }
        return nil
    }
    static let ownWindowPoint = "a Freefall window is at that point; nothing was posted"
    static let ownWindowKeys = "Freefall is the app in front, so keys would go to it; nothing was posted"
    static let ownBoxKeys = "the Freefall command box has the keyboard, so keys would go to it; nothing was posted"
    /// The command box, a non-activating panel, is the key window: keys go
    /// to it though another app is in front. Replaceable in tests.
    public var commandBoxHasKeyboard: () -> Bool = { CommandBoxKeyboard.shared.held }

    /// Freefall's own window is the frontmost one at a global point. Replaceable in tests.
    public lazy var ownWindowAt: (CGPoint) -> Bool = { [unowned self] p in
        guard let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return false
        }
        let own = OwnWindows.snapshot()
        return Self.topOwner(info, at: p, own: self.ownPID, ownClickThrough: own.clickThrough, ownTakingClicks: own.takingClicks,
                             pointer: self.pointerLocation()) == self.ownPID
    }

    /// The pid owning the frontmost window at `p` (Quartz global points), with
    /// the same rows dropped as `clickStack`: alpha 0, the pointer row, and
    /// Freefall's click-through windows; the parts of those that still take
    /// clicks (`ownTakingClicks`) count as Freefall's, on top.
    static func topOwner(_ info: [[String: Any]], at p: CGPoint, own: pid_t, ownClickThrough: Set<Int>,
                         ownTakingClicks: [CGRect], pointer: (x: Double, y: Double)? = nil,
                         windowServer: pid_t? = WindowServerProcess.pid) -> pid_t? {
        if ownTakingClicks.contains(where: { $0.contains(p) }) { return own }
        for w in info {
            guard let b = w[kCGWindowBounds as String] as? [String: CGFloat],
                  let x = b["X"], let y = b["Y"], let bw = b["Width"], let bh = b["Height"] else { continue }
            if let a = (w[kCGWindowAlpha as String] as? NSNumber)?.doubleValue, a <= 0 { continue }
            let owner = (w[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value
            let frame = CGRect(x: x, y: y, width: bw, height: bh)
            if let pointer, let windowServer, owner == windowServer,
               (w[kCGWindowLayer as String] as? NSNumber)?.int32Value == CGWindowLevelForKey(.cursorWindow),
               bw <= pointerMaxSide, bh <= pointerMaxSide,
               frame.insetBy(dx: -0.5, dy: -0.5).contains(CGPoint(x: pointer.x, y: pointer.y)) { continue }
            if owner == own, let n = (w[kCGWindowNumber as String] as? NSNumber)?.intValue, ownClickThrough.contains(n) { continue }
            if frame.contains(p) { return owner }
        }
        return nil
    }

    /// The largest side a pointer row may have, so a larger window at the
    /// cursor level still blocks.
    static let pointerMaxSide: CGFloat = 256
    /// A window covers a display: the same rectangle, give or take a point.
    static func covers(_ window: CGRect, _ display: CGRect) -> Bool {
        abs(window.minX - display.minX) <= 1 && abs(window.minY - display.minY) <= 1
            && abs(window.width - display.width) <= 1 && abs(window.height - display.height) <= 1
    }
    /// The `off_target_window` error line for the brain, plus a note for the
    /// user only. Another app's name never goes to the brain or a model: the
    /// error says just "blocked by another app's window", and the owner's name
    /// (kCGWindowOwnerName; "Window Server" for the menu bar) goes into the
    /// local note for the client log and the pill.
    static func offTarget(app: String, blocker: StackedWindow?) -> (error: String, localNote: LogLine?) {
        guard let blocker else {
            return ("off_target_window: that point is not on a visible part of \(app)'s windows (a gap or the border "
                + "around them); aim inside a visible part of the app", nil)
        }
        let name = blocker.owner.flatMap { $0.isEmpty ? nil : $0 }
        return ("off_target_window: blocked by another app's window", name.map { "Blocked by \($0)" as LogLine } ?? "Blocked by another window")
    }

    /// The real pointer (Quartz points), where a press without a point lands.
    public var pointerLocation: () -> (x: Double, y: Double) = {
        let p = CGEvent(source: nil)?.location ?? .zero
        return (Double(p.x), Double(p.y))
    }

    /// The frontmost app's pid: where drive-mode key events land.
    public var frontmostPID: () -> pid_t? = { Apps.frontmost?.processIdentifier }
    /// Asks macOS to bring a process to the front. The accessibility request
    /// is the fallback: macOS may decline `activate` from an app that is not
    /// active itself.
    var bringForward: (pid_t) -> Void = { pid in
        if NSRunningApplication(processIdentifier: pid)?.activate() != true {
            _ = AXNode.application(pid: pid).set(kAXFrontmostAttribute, kCFBooleanTrue)
        }
    }
    /// The process's window under a global point.
    var windowUnder: (pid_t, CGPoint) -> CGWindowID? = { CGEventPoster.windowID(pid: $0, at: $1) }
    /// Private mode: the process instance capture is bound to (the app the
    /// user shares). The session sets it; nil falls back to the target app
    /// by name, taken once per command.
    public var boundTarget: () -> ProcessIdentity? = { nil }
    /// The process instance is still the one running under its pid.
    public var targetAlive: (ProcessIdentity) -> Bool = { ProcessIdentity.stillBound($0, current: ProcessIdentity.of($0.pid)) }

    func keyTarget() -> ProcessIdentity? {
        if let bound = boundTarget() { return bound }
        return targetApp.flatMap { Apps.find($0)?.processIdentifier }.flatMap { ProcessIdentity.of($0) }
    }

    struct TargetLeftFront: Error {}
    /// Keys refused before they are posted; `message` is the outcome's error.
    struct RefusedKeys: Error { let message: String }
    static let sessionChordRefused = "bad_command: system chord (lock, log out or Force Quit) is never sent"
    static let appOnlyChordRefused = "bad_command: system shortcut (app search, app switcher, screenshot, Dock, "
        + "VoiceOver or a focus key) is not sent while keys go only to the shared app"
    static let modifiedTypeRefused = "bad_command: text is not typed while cmd or control is held (it would run "
        + "shortcuts); release them first"
    /// Chords loginwindow handles even when posted to one process (control+cmd+q
    /// posted to one pid locked a Mac): refused in every acting mode.
    static let sessionChords: [Set<String>] = [
        ["control", "cmd", "q"], ["cmd", "shift", "q"], ["cmd", "option", "shift", "q"],
        ["cmd", "option", "escape"], ["cmd", "option", "shift", "escape"],
    ]
    /// System shortcuts refused where keys go only to the shared app (Private
    /// Drive, Background), whether or not posting to a process reaches the
    /// system: app search, the app switcher, screenshots, the Dock, VoiceOver
    /// and the keyboard focus keys (menu bar, Dock, status menus).
    static let appOnlyChords: [Set<String>] = [
        ["cmd", "space"], ["cmd", "option", "space"], ["cmd", "tab"], ["cmd", "shift", "tab"],
        ["cmd", "option", "d"], ["cmd", "f5"], ["cmd", "option", "f5"],
        ["control", "f2"], ["control", "f3"], ["control", "f8"],
    ] + ["3", "4", "5"].flatMap { k -> [Set<String>] in [["cmd", "shift", k], ["cmd", "shift", "control", k]] }
    /// The chord as compared: names normalized, right-hand modifiers as left,
    /// fn and globe dropped (only control, cmd, option, shift and the main key count).
    static func chordKeys(_ keys: [String]) -> Set<String> {
        Set(keys.compactMap { name in
            let k = Keys.normalize(name) ?? name.lowercased()
            let base = k.hasPrefix("right") && k != "right" ? String(k.dropFirst(5)) : k
            return base == "fn" || base == "globe" ? nil : base
        })
    }
    /// Why these keys down together are never sent, or nil.
    static func refusedChord(_ keys: [String], appOnly: Bool) -> String? {
        let set = chordKeys(keys)
        if sessionChords.contains(set) { return sessionChordRefused }
        return appOnly && appOnlyChords.contains(set) ? appOnlyChordRefused : nil
    }
    static func isSessionChord(_ keys: [String]) -> Bool { sessionChords.contains(chordKeys(keys)) }
    /// Keys go only to the shared app: Private Drive and Background.
    var keysStayInApp: Bool { mode == .background || (mode == .drive && targetApp != nil && restrictClicksToTarget) }
    /// cmd or control is down, so typed text would run shortcuts.
    var shortcutModifierHeld: Bool { !Self.chordKeys(held.keys).isDisjoint(with: ["cmd", "control"]) }
    static let shortcutFlags = (Keys.modifierFlags["cmd"] ?? 0) | (Keys.modifierFlags["control"] ?? 0)
    /// Private Drive: the shared app's pid once keys went to it.
    private(set) var keyPID: pid_t?
    static func isKey(_ e: OSEvent) -> Bool { e.kind == .keyDown || e.kind == .keyUp || e.kind == .unicode }
    static let keysOffTarget = "target_not_front: the shared app is not in front; keys would reach another app"
    static let pressOffTarget = "target_not_front: the shared app did not come to the front; nothing was clicked"
    static let targetChanged = "target_changed: the shared app left the front while typing; stopped and released held keys"
    /// How long drive mode waits for the target to come forward after a click.
    public var frontmostWait: Double = 0.5
    /// How long a click waits for Freefall's own status pill to let it through.
    var pillWait: Double = 0.15
    /// How long `axType` polls `AXValue` after an AX write returns success, so
    /// asynchronous AX trees (Chromium/Electron `contenteditable`) settle before
    /// falling back to key events (which would otherwise insert a duplicate copy).
    public var axTypeSettleTimeout: Double = 0.2
    var axTypeSleep: (useconds_t) -> Void = { usleep($0) }

    public init(mode: InputMode, targetApp: String? = nil, poster: EventPoster? = nil, clock: SessionClock = SessionClock()) {
        self.mode = mode
        self.targetApp = targetApp
        // Dry-run and Guide never get a poster that can reach the OS.
        self.poster = poster ?? (mode == .dryRun || mode == .guide ? RecordingPoster() : CGEventPoster())
        self.clock = clock
    }

    public var inputBackend: String {
        switch mode {
        case .dryRun, .guide: return "none"
        case .background: return "ax+pid"
        case .drive: return "cgevent"
        }
    }

    /// Guide mode's refusal, for every command that is not guide-safe.
    public static let guideRefusal = "guide_mode: Guide never acts; point, circle or say instead"

    // MARK: - Target resolution

    public func targetPID(at point: CGPoint?) -> pid_t? {
        if let name = targetApp {
            return Apps.find(name)?.processIdentifier
        }
        if let p = point, let pid = Apps.pidAt(p, excluding: [ownPID]) { return pid }
        if let path = launchingPath {
            // A Background `open` of an app still launching: its keys wait for
            // it, and never go to the app used before or the one in front.
            guard let pid = waitRunning(path) else { return nil }
            launchingPath = nil
            lastPID = pid
            return pid
        }
        if let last = lastPID { return last }
        if let f = frontmostPID(), f != ownPID { return f }
        return nil
    }

    // MARK: - Execute

    /// Marks the time this executor acts, so nothing it posts can approve
    /// the confirmation pill.
    var injected = InjectedInput.shared

    /// `confirmed`: the user said yes to this line (`WireCommand.confirmed`).
    /// Without it, typing into a password field is refused (`secure_field`).
    /// `activate` (`WireCommand.activate`): a Background `open` brings the
    /// app or folder forward; ignored for every other line and mode.
    public func execute(_ cmd: Command, mapping: Mapping?, confirmed: Bool = false, activate: Bool = false) -> ExecOutcome {
        injected.begin()
        defer { injected.end() }
        let selection = selectedAll
        selectedAll = nil
        // Guide never acts: refused before planning, so nothing is posted or held.
        if mode == .guide && !cmd.isGuideSafe {
            return ExecOutcome(ok: false, error: Self.guideRefusal, via: "none")
        }
        // Lock, log out and Force Quit chords: never, whatever the mode or the
        // path (AX, pid or HID), including keys held earlier. Where keys go only
        // to the shared app, no system shortcut either. Text typed while cmd or
        // control is held would be shortcuts too.
        if mode != .dryRun && mode != .guide {
            if case .press(let keys) = cmd, let why = Self.refusedChord(held.keys + keys, appOnly: keysStayInApp) {
                return ExecOutcome(ok: false, error: why, via: "none")
            }
            if case .type = cmd, shortcutModifierHeld {
                return ExecOutcome(ok: false, error: Self.modifiedTypeRefused, via: "none")
            }
        }
        if cmd.element != nil {  // only executeElement acts on table ids
            return ExecOutcome(ok: false, error: "bad_command: element commands need an element table", via: "none")
        }
        if !confirmed, mode == .background || mode == .drive, Self.goesToFocusedField(cmd), typesIntoSecureField() {
            return Self.secureFieldRefusal
        }
        if case .open(let name) = cmd { return open(name, activate: activate) }
        // The picture travels with the wire command; the session calls copyPicture.
        if case .copyRegion = cmd { return copyPicture(nil) }
        var planHeld = held
        let planned: [OSEvent]
        do {
            planned = try EventPlanner.plan(cmd, mapping: mapping, held: &planHeld)
        } catch {
            return ExecOutcome(ok: false, error: "no_frame_mapping", via: "none")
        }
        let cursor: CGPoint? = cmd.point.flatMap { p in
            mapping.map { m in let g = m.toGlobal(Double(p.x), Double(p.y)); return CGPoint(x: g.x, y: g.y) }
        }
        if cmd.isShow {  // points and ink: the overlay draws them, in every mode
            return ExecOutcome(ok: true, via: "overlay", postedAt: clock.now(), cursor: cursor)
        }
        // A left click on an item of an open menu (a pop-up button's list, a
        // context or menu-bar menu): pressed through Accessibility. The menu
        // runs its own tracking loop: events posted to the app's process never
        // reach it (Background), and a posted click can miss it while it opens
        // or animates (real-119: "Dark" clicked again and again, the value
        // never changed). Not with a key or button held (a modified pick).
        if mode == .drive || mode == .background, case .click(_, _, let button, let count) = cmd,
           button == .left, count == 1, held.isEmpty, let p = cursor, let item = openMenuItemAt(p), menuItemInTarget(item) {
            if pressMenuItem(item) {
                return ExecOutcome(ok: true, via: "ax", postedAt: clock.now(), observed: item.summary, cursor: cursor)
            }
        }
        switch mode {
        case .guide:
            // Only guide-safe commands get here, and they plan no input
            // (a wait plans a sleep, which the session runs off this queue).
            return ExecOutcome(ok: true, via: "noop", postedAt: clock.now(), cursor: cursor)
        case .dryRun:
            held = planHeld
            for e in planned { try? poster.post(e, to: .system) }
            return ExecOutcome(ok: true, via: cmd.isMutating || cursor != nil ? "dry-run" : "noop", postedAt: clock.now(),
                               planned: planned, cursor: cursor)
        case .drive:
            // A release without a point (`release_mouse`) always goes through.
            if targetApp != nil, restrictClicksToTarget, planned.contains(where: { $0.kind == .mouseDown || $0.kind == .scroll || ($0.kind == .mouseUp && $0.x != nil) }) {
                // HID events land on the frontmost window under the point:
                // refuse any where that is not the target app's.
                OwnWindows.yieldPill()
                guard var stack = windowStack() else {
                    return ExecOutcome(ok: false, error: "no_target_app", via: "none", planned: planned, cursor: cursor)
                }
                // Freefall's own pill is over the point: it yields within a frame or two.
                let deadline = Date().addingTimeInterval(pillWait)
                while CaptureSource.offTarget(planned, stack: stack, pointer: pointerLocation())?.blocker?.owner == "Freefall",
                      Date() < deadline {
                    usleep(10_000)
                    stack = windowStack() ?? []
                }
                if let off = CaptureSource.offTarget(planned, stack: stack, pointer: pointerLocation()) {
                    let msg = Self.offTarget(app: targetApp ?? "the target app", blocker: off.blocker)
                    var out = ExecOutcome(ok: false, error: msg.error, via: "none", planned: planned, cursor: cursor)
                    out.localNote = msg.localNote
                    return out
                }
                if let press = planned.first(where: { $0.kind == .mouseDown }), let refused = frontBeforePress(press) {
                    return ExecOutcome(ok: false, error: refused, via: "none", planned: planned, cursor: cursor)
                }
            }
            // Private mode: HID keys go to whatever app is in front, and focus
            // can move between the chunks of one long `type`. Each key down
            // and each typed chunk first checks the bound target is still the
            // frontmost app; on a change nothing more is typed and held keys
            // are let go. (Whole-display Drive acts on any app, as before.)
            // Keys go to the shared app's process, not the HID stream, so a
            // panel that takes keyboard focus while the app stays in front
            // (Spotlight, Alfred, the emoji picker) and system shortcuts
            // (screenshots) never get them. Clicks stay HID events.
            var keyGuard: (() -> Bool)?
            var keysTo: PostTarget?
            if targetApp != nil, restrictClicksToTarget {
                if planned.contains(where: { $0.kind == .keyDown || $0.kind == .unicode }) {
                    guard let target = keyTarget() else {
                        releaseAll()  // keys an earlier `hold` line left down
                        return ExecOutcome(ok: false, error: "no_target_app", via: "none", planned: planned, cursor: cursor)
                    }
                    // Brought forward for the first key only, never once
                    // anything was typed.
                    guard comesToFront(target) else {
                        releaseAll()
                        return ExecOutcome(ok: false, error: Self.keysOffTarget, via: "none", planned: planned, cursor: cursor)
                    }
                    keyGuard = { [unowned self] in self.frontmostPID() == target.pid && self.targetAlive(target) }
                    keyPID = target.pid
                }
                // A release goes where its key went down.
                keysTo = keyPID.map { .process($0) }
            }
            // Never Freefall itself: a click on its command box or Settings
            // switched the app to Dry-run once. Private Drive refuses its
            // windows above as another app's; elsewhere HID events land on
            // whatever is on top, and keys on the app in front.
            if let why = ownWindowRefusal(planned, keysToPID: keysTo != nil) {
                return ExecOutcome(ok: false, error: "stale_target", via: "none", observed: ["detail": why],
                                   planned: planned, cursor: cursor)
            }
            let t = clock.now()
            do {
                try postAll(planned, to: .system, keysTo: keysTo, beforeKey: keyGuard)
            } catch is TargetLeftFront {
                // Keys stop only on the pid path, so what went out went to the pid.
                return ExecOutcome(ok: false, error: Self.targetChanged, via: keysTo != nil ? "pid-events" : "hid-events",
                                   postedAt: t, planned: planned, cursor: cursor)
            } catch let refused as RefusedKeys {
                return ExecOutcome(ok: false, error: refused.message, via: "none", planned: planned, cursor: cursor)
            } catch {
                return ExecOutcome(ok: false, error: "\(error)", via: "hid-events", planned: planned, cursor: cursor)
            }
            // Keys posted to the shared app's process are not HID events.
            let via = planned.isEmpty ? "noop"
                : keysTo != nil && planned.allSatisfy({ Self.isKey($0) || $0.kind == .sleep }) ? "pid-events" : "hid-events"
            return ExecOutcome(ok: true, via: via, postedAt: t, planned: planned, cursor: cursor)
        case .background:
            return background(cmd, planned: planned, planHeld: planHeld, cursor: cursor, selection: selection, mapping: mapping)
        }
    }

    /// `beforeKey`: checked before each key down and unicode chunk; false
    /// stops the batch (held keys are released) with `TargetLeftFront`.
    /// `keysTo`: where key and unicode events go instead of `target`
    /// (Private Drive: the shared app's pid).
    func postAll(_ evs: [OSEvent], to target: PostTarget, keysTo: PostTarget? = nil, beforeKey: (() -> Bool)? = nil) throws {
        do {
            for e in evs {
                if let beforeKey, e.kind == .keyDown || e.kind == .unicode, !beforeKey() { throw TargetLeftFront() }
                // Lock, log out and Force Quit chords reach loginwindow even when
                // posted to one process: never, in any acting mode, however the
                // keys were held. Nor system shortcuts where keys stay in the
                // app, nor text while cmd or control is down.
                if e.kind == .keyDown, let key = e.key, let why = Self.refusedChord(held.keys + [key], appOnly: keysStayInApp) {
                    throw RefusedKeys(message: why)
                }
                if e.kind == .unicode, shortcutModifierHeld || e.flags & Self.shortcutFlags != 0 {
                    throw RefusedKeys(message: Self.modifiedTypeRefused)
                }
                try poster.post(e, to: Self.isKey(e) ? keysTo ?? target : target)
                if e.kind != .sleep { postedCount += 1 }
                let at = e.x.flatMap { x in e.y.map { CGPoint(x: x, y: $0) } }
                // Track only events actually posted, including partial chords and drags.
                switch e.kind {
                case .keyDown:
                    if let key = e.key, !held.keys.contains(key) { held.keys.append(key) }
                case .keyUp: held.keys.removeAll { $0 == e.key }
                case .mouseDown:
                    held.button = e.button
                    pressedAt = at ?? lastPoint  // `hold mouse` goes down where the last move left the pointer
                case .mouseUp:
                    held.button = nil
                    pressedAt = nil
                default: break
                }
                if let at { lastPoint = at }
            }
        } catch {
            releaseAll()
            throw error
        }
    }

    func background(_ cmd: Command, planned: [OSEvent], planHeld: HeldState, cursor: CGPoint?, selection: SelectedAll?,
                    mapping: Mapping? = nil) -> ExecOutcome {
        func fail(_ why: String) -> ExecOutcome { ExecOutcome(ok: false, error: why, via: "none", planned: planned, cursor: cursor) }

        switch cmd {
        case .say, .done, .note, .taskAdd, .taskActivate, .taskDone:
            return ExecOutcome(ok: true, via: "noop", postedAt: clock.now(), planned: planned)
        case .wait(let ms):
            usleep(useconds_t(max(0, ms)) * 1000)
            return ExecOutcome(ok: true, via: "noop", postedAt: clock.now(), planned: planned)
        case .inspect:
            guard let p = cursor, let pid = targetPID(at: p) else { return fail("no_target_app") }
            let node = AXNode.application(pid: pid).element(at: p)
            return ExecOutcome(ok: true, via: "ax-read", postedAt: clock.now(), observed: node?.summary ?? [:], planned: planned, cursor: cursor)
        default:
            break
        }

        guard let pid = targetPID(at: cursor) else { return fail("no_target_app") }
        // Never Freefall itself (a shared app named Freefall, a pid it was told).
        if pid == ownPID {
            return ExecOutcome(ok: false, error: "stale_target", via: "none",
                               observed: ["detail": "the events would go to Freefall itself; nothing was posted"])
        }
        if !held.isEmpty && lastPID != pid {
            releaseAll()
            return fail("target_changed")
        }
        // A file window (Open or Save) run by macOS's panel service: neither
        // AX nor events to a pid reach it here, yet both report success
        // (public #2977). Refuse before anything is sent, never a false ok.
        if let why = Self.fileWindowRefusal(planned, windows: serviceFileWindows(pid)) {
            return fail(why)
        }
        lastPID = pid
        launchingPath = nil  // a click on another app names where keys go now
        if let selection, case .type(let text) = cmd {
            return replaceSelection(selection, text: text, pid: pid, requested: nil, planned: planned)
        }
        let app = AXNode.application(pid: pid)

        // Chromium browsers and Electron apps: their pages take no mouse
        // events posted to the process, and show their tree to Accessibility
        // only once asked (public #2526, #2137, #1297).
        let web = planned.contains(where: { $0.kind == .mouseDown }) && webContentApp(pid)
        if web { exposeWebTree(pid) }

        // AX first.
        switch preferAX ? cmd : .wait(ms: 0) {
        case .click(_, _, let button, let count) where button == .left && count == 1:
            if let p = cursor {
                if let out = axClickAt(pid, p, web, planned) { return out }
                // A page whose tree was just asked for builds it in the
                // background: look again for a short while.
                let deadline = clock.now() + (web ? webTreeWait : 0)
                while clock.now() < deadline {
                    usleep(50_000)
                    if let out = axClickAt(pid, p, web, planned) { return out }
                }
            }
        case .type(let text):
            if let out = axType(text, app: app, planned: planned) { return out }
        case .press(let keys) where Self.isSelectAll(keys, held: planHeld):
            if let node = app.focused, node.pid == pid, node.isText, !node.isSecure {
                guard let process = ProcessIdentity.of(pid) else { return fail("stale_target") }
                return selectAll(field: AXTextField(node), pid: pid, planned: planned) { requested in
                    guard ProcessIdentity.stillBound(process, current: ProcessIdentity.of(pid)),
                          let focused = app.focused, focused.pid == pid, CFEqual(focused.element, node.element),
                          focused.isText, !focused.isSecure, focused.enabled else { return false }
                    return requested.map { CFEqual($0.element, focused.element) } ?? true
                }
            }
        case .press(let keys) where keys.count == 1:
            if let out = axPress(keys[0], app: app, planned: planned) { return out }
        case .scroll(_, _, let dx, let dy) where held.isEmpty:
            // A scroll posted to the process moves nothing (public #2673).
            if let p = cursor {
                let d = mapping.map { $0.scaleDelta(Double(dx), Double(dy)) } ?? (Double(dx), Double(dy))
                if let out = axScroll(scrollersAt(pid, p), dx: d.0, dy: d.1, planned: planned, cursor: p) { return out }
            }
        default:
            break
        }

        // A page in such an app drops mouse events posted to its process, so
        // posting them would report a click that never happened. Only the
        // app's own controls (tab strip, toolbar), shown to be outside any
        // page, keep the events; a point that cannot be placed (no hit yet, a
        // busy app, a very deep page) is refused.
        if web {
            let native = (cursor ?? lastPoint).map { onNativeUI(pid, $0) } ?? false
            if !native { return fail(Self.webClickRefused) }
        }

        // Fallback: events to the process; the real pointer stays put.
        let t = clock.now()
        do {
            try postAll(planned, to: .process(pid))
        } catch let refused as RefusedKeys {
            return fail(refused.message)
        } catch {
            return fail("\(error)")
        }
        var observed: [String: String] = ["pid": String(pid)]
        if let f = app.focused { observed.merge(f.summary.mapValues { $0 }, uniquingKeysWith: { a, _ in a }) }
        return ExecOutcome(ok: true, via: planned.isEmpty ? "noop" : "pid-events", postedAt: t, observed: observed, planned: planned, cursor: cursor)
    }

    // MARK: - File windows from the panel service (public #2977)

    /// The process that draws Open and Save panels for apps that do not run
    /// their own (Safari's "Choose File" window, sandboxed apps).
    static let panelServiceBundleID = "com.apple.appkit.xpc.openAndSavePanelService"
    static let fileWindowRefused = "file_window_unreachable: a macOS file window (Open or Save) is open there, and "
        + "Background mode cannot click or type in it; nothing was sent. Ask the user to close or use it, or to "
        + "switch to Drive mode"

    /// Global rects (Quartz points) of the panel service's file windows over
    /// `pid`'s windows; all of them when `pid` is the panel service itself.
    /// Replaceable in tests.
    public lazy var serviceFileWindows: (pid_t) -> [CGRect] = { pid in
        guard let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return []
        }
        var known: [pid_t: Bool] = [:]
        return Self.fileWindows(info, over: pid) { owner in
            if let k = known[owner] { return k }
            let found = NSRunningApplication(processIdentifier: owner)?.bundleIdentifier == Self.panelServiceBundleID
            known[owner] = found
            return found
        }
    }

    /// From CGWindowListCopyWindowInfo rows (front to back): the panel
    /// service's windows that sit in front of one of `pid`'s windows and
    /// overlap it (a sheet or a panel the app opened). A panel of another
    /// app's elsewhere on screen does not count.
    static func fileWindows(_ info: [[String: Any]], over pid: pid_t, isPanelService: (pid_t) -> Bool) -> [CGRect] {
        let service = isPanelService(pid)
        var panels: [CGRect] = []
        var out: [CGRect] = []
        for w in info {
            guard let owner = (w[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value,
                  let b = w[kCGWindowBounds as String] as? [String: CGFloat] else { continue }
            if let a = (w[kCGWindowAlpha as String] as? NSNumber)?.doubleValue, a <= 0 { continue }
            let r = CGRect(x: b["X"] ?? 0, y: b["Y"] ?? 0, width: b["Width"] ?? 0, height: b["Height"] ?? 0)
            if owner == pid {
                if service { out.append(r); continue }
                // The panels in front of this window that overlap it.
                for p in panels where p.intersects(r) && !out.contains(p) { out.append(p) }
            } else if isPanelService(owner) {
                panels.append(r)
            }
        }
        return out
    }

    /// Why these planned events would go nowhere, or nil: a key or text while
    /// such a file window is open (it has the keyboard), or a press, move,
    /// drag or scroll inside one. Releases always go through.
    static func fileWindowRefusal(_ planned: [OSEvent], windows: [CGRect]) -> String? {
        guard !windows.isEmpty else { return nil }
        let inside: (CGPoint) -> Bool = { p in windows.contains { $0.contains(p) } }
        for e in planned {
            switch e.kind {
            case .keyDown, .unicode:
                return fileWindowRefused
            case .mouseDown, .mouseMove, .mouseDrag, .scroll:
                if let x = e.x, let y = e.y, inside(CGPoint(x: x, y: y)) { return fileWindowRefused }
            default:
                break
            }
        }
        return nil
    }

    /// Background clicks into a Chromium browser or an Electron app: nothing
    /// pressable or focusable was found at the point through Accessibility,
    /// and its pages ignore mouse events posted to the process.
    static let webClickRefused = "background_web_click: this app's web pages ignore background clicks, and no link, "
        + "button or field was found at that point, so nothing was clicked"

    /// A Chromium browser or an Electron app. Replaceable in tests.
    public lazy var webContentApp: (pid_t) -> Bool = { pid in
        let running = NSRunningApplication(processIdentifier: pid)
        let electron = running?.bundleURL?.appendingPathComponent("Contents/Frameworks/Electron Framework.framework")
        return SecureFieldMask.wantsManualAccessibility(
            bundleID: running?.bundleIdentifier,
            electron: electron.map { FileManager.default.fileExists(atPath: $0.path) } ?? false)
    }
    /// Asks the app to build its pages' accessibility tree (once per process;
    /// set back when the session ends). Replaceable in tests.
    var exposeWebTree: (pid_t) -> Void = { SecureFieldMask.enableManualAccessibility(pid: $0) }
    /// The AX press or focus for a left click at a global point, or nil when
    /// none applies. `web`: a page in a Chromium browser or an Electron app.
    /// Replaceable in tests.
    lazy var axClickAt: (pid_t, CGPoint, Bool, [OSEvent]) -> ExecOutcome? = { [unowned self] pid, p, web, planned in
        guard let hit = Self.appForHitTest(pid).elementOrDeepest(at: p) else { return nil }
        return self.axClick(hit, planned: planned, cursor: p, web: web)
    }
    /// The point is on the app's own controls, shown to be outside any web
    /// page (`provenNative`). Replaceable in tests.
    lazy var onNativeUI: (pid_t, CGPoint) -> Bool = { pid, p in
        guard let hit = Self.appForHitTest(pid).elementOrDeepest(at: p) else { return Self.provenNative(nil) }
        var roles: [String] = []
        var node: AXNode? = hit
        var top: AXNode?
        while let n = node, roles.count < Self.nativeWalkLimit {
            roles.append(n.role)
            if n.role == "AXWindow" || n.role == "AXApplication" { top = n; break }
            node = n.parent
        }
        // A window whose page tree is not built yet shows no AXWebArea at all,
        // so its page would pass as the window itself.
        let built = top.map { w in w.first(maxNodes: 2000) { $0.role == "AXWebArea" } != nil } ?? false
        return Self.provenNative(roles, pageTreeBuilt: built)
    }
    /// How far up a point's ancestry is followed to place it.
    static let nativeWalkLimit = 64

    /// The roles from the element at a point up its parents (nil: the hit
    /// test found nothing) show native app UI: they reach the window or the
    /// application with no web page (AXWebArea) on the way. Anything else
    /// (no hit, a walk cut short, a page) is not shown to be native, nor is
    /// anything in a window whose page tree is not built (`pageTreeBuilt`
    /// false: no AXWebArea anywhere in it, so a page cannot be told from
    /// the window).
    static func provenNative(_ roles: [String]?, pageTreeBuilt: Bool = true) -> Bool {
        guard pageTreeBuilt, let roles, let top = roles.last, top == "AXWindow" || top == "AXApplication" else { return false }
        return !roles.contains("AXWebArea")
    }
    /// The item of an open menu at a global point, of an app other than
    /// Freefall, or nil. The app answers its own hit test first, so
    /// Freefall's overlay cannot hide its menu: while the pointer is over a
    /// pill the overlay takes mouse events, and a system-wide hit test
    /// then fails anywhere on that screen (probe on a test Mac: error -25208,
    /// while Safari's own element still found its menu item). Replaceable
    /// in tests.
    public lazy var openMenuItemAt: (CGPoint) -> AXNode? = { [unowned self] p in
        var hits: [AXNode] = []
        let target = self.targetApp.flatMap { Apps.find($0)?.processIdentifier }
        if let pid = Self.menuHitPID(target: target, under: Apps.pidAt(p, excluding: [self.ownPID]), own: self.ownPID) {
            let app = AXNode.application(pid: pid)
            AXUIElementSetMessagingTimeout(app.element, 0.1)
            if let h = app.element(at: p) { hits.append(h) }
        }
        if hits.isEmpty {
            let sys = AXNode.systemWide
            AXUIElementSetMessagingTimeout(sys.element, 0.1)
            if let h = sys.element(at: p), h.pid != self.ownPID { hits.append(h) }
        }
        guard let hit = hits.first else { return nil }
        var roles: [String] = []
        var nodes: [AXNode] = []
        var n: AXNode? = hit
        while let x = n, roles.count < 4 {
            roles.append(x.role)
            nodes.append(x)
            n = x.parent
        }
        guard let i = Self.openMenuItemIndex(roles), nodes[i].enabled else { return nil }
        return nodes[i]
    }

    /// Whose element answers the menu hit test at a point: the shared app,
    /// else the app whose window is under it (Freefall excluded). Never
    /// Freefall itself: its overlay covers every screen.
    static func menuHitPID(target: pid_t?, under: pid_t?, own: pid_t) -> pid_t? {
        guard let pid = target ?? under, pid != own, pid > 0 else { return nil }
        return pid
    }

    /// Where, in the roles from a hit up its parents, the menu item of an
    /// open menu is: an AXMenuItem (the hit or up to two levels up, for its
    /// title or image) whose parent is an AXMenu. Nil otherwise: a menu bar
    /// title (AXMenuBarItem) is not an open menu's item.
    static func openMenuItemIndex(_ roles: [String]) -> Int? {
        for (i, r) in roles.prefix(3).enumerated() where r == "AXMenuItem" {
            return i + 1 < roles.count && roles[i + 1] == "AXMenu" ? i : nil
        }
        return nil
    }

    /// Presses a menu item. Replaceable in tests.
    var pressMenuItem: (AXNode) -> Bool = { $0.perform(kAXPressAction) }

    /// With a shared app, only its own menus are pressed.
    func menuItemInTarget(_ item: AXNode) -> Bool {
        guard let name = targetApp else { return true }
        return Apps.find(name)?.processIdentifier == item.pid
    }

    /// The app element with a short messaging timeout, so a busy browser
    /// cannot hold a click for the default 6 s per call.
    static func appForHitTest(_ pid: pid_t) -> AXNode {
        let app = AXNode.application(pid: pid)
        AXUIElementSetMessagingTimeout(app.element, 0.2)
        return app
    }
    /// How long a Background click into a page looks again for a link, button
    /// or field once nothing was found (a tree just asked for is built late).
    var webTreeWait: Double = 0.3
    /// How far up from the hit a click into a page looks: links and buttons
    /// wrap images, text and groups (a thumbnail is often 5 levels down).
    static let webLevels = 8

    /// Press a button-like element, or focus a text element, up from the
    /// hit: 4 levels, or in a page (`web`) 8 levels, where any element with
    /// a press action counts (Chromium gives it to rows, cards and anything
    /// with a click handler), never past the page itself.
    func axClick(_ hit: AXNode, planned: [OSEvent], cursor: CGPoint, web: Bool = false) -> ExecOutcome? {
        var node: AXNode? = hit
        for _ in 0..<(web ? Self.webLevels : 4) {
            guard let n = node, n.role != "AXWebArea" else { break }
            if n.isText {
                let t = clock.now()
                guard n.set(kAXFocusedAttribute, kCFBooleanTrue) else { return nil }
                lastFocused = n
                var obs = n.summary
                obs["focused"] = String(AXNode.application(pid: n.pid).focused.map { CFEqual($0.element, n.element) } ?? false)
                return ExecOutcome(ok: true, via: "ax-focus", postedAt: t, observed: obs, planned: planned, cursor: cursor)
            }
            if web || AXNode.pressRoles.contains(n.role), n.actions.contains(kAXPressAction) {
                let t = clock.now()
                guard n.perform(kAXPressAction) else { return nil }
                return ExecOutcome(ok: true, via: "ax-press", postedAt: t, observed: n.summary, planned: planned, cursor: cursor)
            }
            node = n.parent
        }
        return nil
    }

    /// One axis of a scroll area, behind a seam for tests: its scroll bar's
    /// value (0 at the top or left edge, 1 at the end) and how far the
    /// content reaches past the visible part, in points.
    struct AXScroller {
        var hidden: Double
        var readValue: () -> Double?
        var setValue: (Double) -> Bool
    }

    /// The nearest scroll area at a point with something to scroll, per axis.
    struct Scrollers {
        var vertical: AXScroller?
        var horizontal: AXScroller?
    }

    /// What can scroll at a global point in `pid`. Replaceable in tests.
    lazy var scrollersAt: (pid_t, CGPoint) -> Scrollers = { pid, p in Self.liveScrollers(pid: pid, at: p) }

    /// The scroll bar value after scrolling `points` (positive: down or
    /// right), kept inside 0...1.
    static func scrolledValue(_ value: Double, by points: Double, hidden: Double) -> Double {
        guard hidden > 0 else { return value }
        return min(1, max(0, value + points / hidden))
    }

    /// Background scroll through Accessibility: sets the scroll bar of the
    /// nearest scroll area for each axis that moves. nil (events to the
    /// process instead) when an axis has no scroll bar, or the app ignored
    /// the new value before anything moved. A scroll already at its end is
    /// done: nothing can move. Once one axis moved, a second axis that fails
    /// is reported (`failed`), never posted again as events.
    func axScroll(_ s: Scrollers, dx: Double, dy: Double, planned: [OSEvent], cursor: CGPoint) -> ExecOutcome? {
        let axes = [("vertical", dy, s.vertical), ("horizontal", dx, s.horizontal)].filter { $0.1 != 0 }
        guard !axes.isEmpty else { return nil }
        var steps: [(AXScroller, Double, Double)] = []
        for (_, d, bar) in axes {
            guard let bar, let v = bar.readValue(), v.isFinite else { return nil }
            steps.append((bar, v, Self.scrolledValue(v, by: d, hidden: bar.hidden)))
        }
        let t = clock.now()
        var observed: [String: String] = [:]
        var moved = false
        for ((name, _, _), (bar, from, to)) in zip(axes, steps) {
            if abs(to - from) < 1e-9 {
                observed[name] = "at_end"
                continue
            }
            guard bar.setValue(to), let now = settledValue(bar, from: from) else {
                if !moved { return nil }
                observed[name] = "failed"
                continue
            }
            moved = true
            observed[name] = String(format: "%.3f", now)
        }
        return ExecOutcome(ok: true, via: "ax-scroll", postedAt: t, observed: observed, planned: planned, cursor: cursor)
    }

    /// How long a scroll bar may take to show its new value (WebKit applies
    /// it asynchronously).
    var scrollSettle: Double = 0.1

    /// The scroll bar's value once it moved from `from`, read again for up to
    /// `scrollSettle` seconds; nil when it never moved.
    func settledValue(_ bar: AXScroller, from: Double) -> Double? {
        let deadline = clock.now() + scrollSettle
        while true {
            if let v = bar.readValue(), v.isFinite, abs(v - from) > 1e-9 { return v }
            if clock.now() >= deadline { return nil }
            usleep(10_000)
        }
    }

    /// From the element at the point up to the nearest scroll area whose
    /// content reaches past it, per axis (an inner text view with nothing to
    /// scroll gives way to the page around it), up to the window. Web pages
    /// nest deep, so the walk is bounded by the window, not a few levels.
    static func liveScrollers(pid: pid_t, at p: CGPoint) -> Scrollers {
        var out = Scrollers()
        let app = AXNode.application(pid: pid)
        AXUIElementSetMessagingTimeout(app.element, 0.2)  // a busy app cannot hold the scroll for 6 s per call
        var node = app.elementOrDeepest(at: p)
        for _ in 0..<64 {
            guard let n = node, out.vertical == nil || out.horizontal == nil,
                  n.role != "AXWindow", n.role != "AXApplication" else { break }
            if n.role == "AXScrollArea" {
                if out.vertical == nil { out.vertical = scroller(n, bar: kAXVerticalScrollBarAttribute, vertical: true) }
                if out.horizontal == nil { out.horizontal = scroller(n, bar: kAXHorizontalScrollBarAttribute, vertical: false) }
            }
            node = n.parent
        }
        return out
    }

    static func scroller(_ area: AXNode, bar name: String, vertical: Bool) -> AXScroller? {
        // The document is the largest child that is not a scroll bar (not a ruler).
        guard let bar = area.node(name), bar.isSettable(kAXValueAttribute), let visible = area.frame,
              let content = area.children.filter({ $0.role != "AXScrollBar" }).compactMap(\.frame)
                  .max(by: { $0.width * $0.height < $1.width * $1.height }) else { return nil }
        let hidden = Double(vertical ? content.height - visible.height : content.width - visible.width)
        guard hidden > 1 else { return nil }
        return AXScroller(hidden: hidden, readValue: { (bar.attr(kAXValueAttribute) as? NSNumber)?.doubleValue },
                          setValue: { bar.set(kAXValueAttribute, NSNumber(value: $0)) })
    }

    /// Testable seam for `axType`: wraps the AX attributes of one focused text field.
    struct AXTextField {
        var isSecure: Bool
        var readValue: () -> String?
        var isSettable: (String) -> Bool
        var set: (String, String) -> Bool
        var summary: () -> [String: String]
        var readRange: () -> NSRange? = { nil }
        var setRange: (NSRange) -> Bool = { _ in false }

        init(_ node: AXNode) {
            isSecure = node.isSecure
            readValue = { node.value }
            isSettable = { node.isSettable($0) }
            set = { node.set($0, $1 as CFString) }
            summary = { node.summary }
            readRange = {
                guard let raw = node.attr(kAXSelectedTextRangeAttribute), CFGetTypeID(raw) == AXValueGetTypeID() else { return nil }
                var r = CFRange()
                guard AXValueGetValue(raw as! AXValue, .cfRange, &r) else { return nil }
                return NSRange(location: r.location, length: r.length)
            }
            setRange = { range in
                var r = CFRange(location: range.location, length: range.length)
                guard let value = AXValueCreate(.cfRange, &r) else { return false }
                return node.set(kAXSelectedTextRangeAttribute, value)
            }
        }

        init(isSecure: Bool = false, readValue: @escaping () -> String?, isSettable: @escaping (String) -> Bool,
             set: @escaping (String, String) -> Bool, summary: @escaping () -> [String: String] = { ["role": "AXTextArea"] })
        {
            self.isSecure = isSecure
            self.readValue = readValue
            self.isSettable = isSettable
            self.set = set
            self.summary = summary
        }
    }

    struct SelectedAll {
        let pid: pid_t
        let field: AXTextField
        let matchesFocus: (AXNode?) -> Bool
        let range: NSRange
        let valueHash: Int  // detect edits without retaining the field's text
    }

    static func isSelectAll(_ keys: [String], held: HeldState) -> Bool {
        held.isEmpty && keys.count == 2 && keys.contains("a") && (keys.contains("cmd") || keys.contains("rightcmd"))
    }

    /// A background app can ignore posted shortcuts. Verify the selection
    /// in the field before acknowledging Cmd+A.
    func selectAll(field: AXTextField, pid: pid_t, planned: [OSEvent], matchesFocus: @escaping (AXNode?) -> Bool) -> ExecOutcome {
        selectedAll = nil
        let t = clock.now()
        guard !field.isSecure, matchesFocus(nil), let value = field.readValue() else {
            return ExecOutcome(ok: false, error: "stale_target", via: "none")
        }
        let range = NSRange(location: 0, length: value.utf16.count)
        guard field.isSettable(kAXSelectedTextRangeAttribute), field.setRange(range), field.readRange() == range else {
            return ExecOutcome(ok: false, error: "selection_unverified", via: "none")
        }
        selectedAll = SelectedAll(pid: pid, field: field, matchesFocus: matchesFocus, range: range, valueHash: value.hashValue)
        return ExecOutcome(ok: true, via: "ax-select-all", postedAt: t, planned: planned)
    }

    /// Refocusing can collapse the selection. Replace in place and check the
    /// whole result, even when the original text already matched.
    func replaceSelection(_ selection: SelectedAll, text: String, pid: pid_t, requested: AXNode?, planned: [OSEvent]) -> ExecOutcome {
        let field = selection.field
        guard mode == .background, preferAX, held.isEmpty, selection.pid == pid, selection.matchesFocus(requested),
              let value = field.readValue(), value.utf16.count == selection.range.length,
              value.hashValue == selection.valueHash, field.readRange() == selection.range else {
            return ExecOutcome(ok: false, error: "stale_target", via: "none")
        }
        let t = clock.now()
        let expected = Self.normalizeAXText(text)
        guard let attribute = [kAXSelectedTextAttribute, kAXValueAttribute].first(where: field.isSettable),
              field.set(attribute, text), waitForAXValue(field, matching: { Self.normalizeAXText($0) == expected }) != nil else {
            // An ambiguous write must never be retried as an append.
            return ExecOutcome(ok: false, error: "replacement_unverified", via: "none")
        }
        return ExecOutcome(ok: true, via: attribute == kAXSelectedTextAttribute ? "ax-insert" : "ax-value",
                           postedAt: t, observed: field.summary(), planned: planned)
    }

    static func normalizeAXText(_ s: String) -> String {
        s.replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")
            .replacingOccurrences(of: "\u{00A0}", with: " ")
    }

    static func occurrenceCount(of needle: String, in haystack: String) -> Int {
        guard !needle.isEmpty else { return 0 }
        var count = 0
        var start = haystack.startIndex
        while let range = haystack.range(of: needle, range: start..<haystack.endIndex) {
            count += 1
            start = range.upperBound
        }
        return count
    }

    /// True when `after` reflects inserting `text` into `before`, allowing
    /// editor normalization (e.g. Electron/Chromium `contenteditable` reporting
    /// `"\n"` when empty and `text + "\n"` after insert, or NBSP spaces).
    static func didAXInsert(_ text: String, before: String, after: String, requireCountIncrease: Bool) -> Bool {
        let normText = normalizeAXText(text)
        guard !normText.isEmpty else { return false }
        let normBefore = normalizeAXText(before)
        let normAfter = normalizeAXText(after)
        guard normAfter != normBefore, normAfter.contains(normText) else { return false }
        if requireCountIncrease && normBefore.contains(normText) {
            return occurrenceCount(of: normText, in: normAfter) > occurrenceCount(of: normText, in: normBefore)
        }
        return true
    }

    func waitForAXInsert(_ text: String, before: String, field: AXTextField, requireCountIncrease: Bool) -> String? {
        waitForAXValue(field) { Self.didAXInsert(text, before: before, after: $0, requireCountIncrease: requireCountIncrease) }
    }

    func waitForAXValue(_ field: AXTextField, matching accept: (String) -> Bool) -> String? {
        let stepUs: useconds_t = 10_000  // 10 ms
        let maxPolls = max(0, Int((axTypeSettleTimeout * 1000 / 10).rounded()))
        for attempt in 0...maxPolls {
            if let after = field.readValue(), accept(after) { return after }
            if attempt < maxPolls { axTypeSleep(stepUs) }
        }
        return nil
    }

    /// Insert text into the focused text element of the app.
    func axType(_ text: String, app: AXNode, planned: [OSEvent]) -> ExecOutcome? {
        let candidates = [app.focused, lastFocused].compactMap { $0 }.filter { $0.isText && $0.pid == app.pid }
        guard let node = candidates.first else { return nil }
        return axType(text, field: AXTextField(node), planned: planned)
    }

    func axType(_ text: String, field: AXTextField, planned: [OSEvent]) -> ExecOutcome? {
        guard !text.isEmpty else { return nil }
        let before = field.isSecure ? "" : (field.readValue() ?? "")
        let t = clock.now()
        // 1) Replace the selection (inserts at the caret, like typing).
        if field.isSettable(kAXSelectedTextAttribute), field.set(kAXSelectedTextAttribute, text) {
            if field.isSecure {
                return ExecOutcome(ok: true, via: "ax-insert", postedAt: t, observed: field.summary(), planned: planned)
            }
            if let after = waitForAXInsert(text, before: before, field: field, requireCountIncrease: false) {
                var obs = field.summary()
                obs["value"] = after
                return ExecOutcome(ok: true, via: "ax-insert", postedAt: t, observed: obs, planned: planned)
            }
        }
        // 2) Set the whole value. Empty Chromium/Electron `contenteditable`
        // fields report `"\n"` as their empty-block sentinel; drop it so we do
        // not prepend a stray leading newline/space before the dictated text.
        let nextValue = (before == "\n" || before == "\r\n") && !text.hasPrefix("\n") ? text : before + text
        if field.isSettable(kAXValueAttribute), field.set(kAXValueAttribute, nextValue) {
            if field.isSecure {
                return ExecOutcome(ok: true, via: "ax-value", postedAt: clock.now(), observed: field.summary(), planned: planned)
            }
            if let after = waitForAXInsert(text, before: before, field: field, requireCountIncrease: true) {
                var obs = field.summary()
                obs["value"] = after
                return ExecOutcome(ok: true, via: "ax-value", postedAt: clock.now(), observed: obs, planned: planned)
            }
        }
        return nil
    }

    /// Return confirms and Escape cancels the focused element (or its immediate
    /// combo/search field wrapper, such as a browser address bar) when supported.
    func axPress(_ key: String, app: AXNode, planned: [OSEvent]) -> ExecOutcome? {
        guard let f = app.focused else { return nil }
        let action: String
        switch key {
        case "return": action = kAXConfirmAction
        case "escape": action = kAXCancelAction
        default: return nil
        }
        let t = clock.now()
        guard let node = Self.confirmWalk(from: f, action: action, pid: app.pid, parent: { $0.parent }, role: { $0.role },
                                          nodePid: { $0.pid }, actions: { $0.actions }, perform: { $0.perform($1) })
        else { return nil }
        return ExecOutcome(ok: true, via: "ax-confirm", postedAt: t, observed: node.summary, planned: planned)
    }

    /// Roles an ancestor may have for Return/Escape to confirm it in place of
    /// the focused field (a browser address bar's combo box, for example).
    static let fieldWrapperRoles: Set<String> = ["AXComboBox", "AXSearchField", "AXTextField"]

    /// Performs `action` on the focused node, or on up to two field-wrapper
    /// ancestors, and returns the node that took it. Every node must belong to
    /// the target `pid`: the walk never leaves the target app. Testable seam.
    static func confirmWalk<N>(from start: N, action: String, pid: pid_t, parent: (N) -> N?, role: (N) -> String,
                               nodePid: (N) -> pid_t, actions: (N) -> [String], perform: (N, String) -> Bool) -> N? {
        var candidate: N? = start
        for step in 0...2 {
            guard let node = candidate, nodePid(node) == pid else { return nil }
            if step > 0 && !fieldWrapperRoles.contains(role(node)) { return nil }
            if actions(node).contains(action) {
                // A refused action ends the walk: the key then goes to the
                // process as events, as before, and is not confirmed twice.
                return perform(node, action) ? node : nil
            }
            candidate = parent(node)
        }
        return nil
    }

    // MARK: - open "name"

    /// Name -> app or folder on this Mac (OpenTarget), else a running app by
    /// name or bundle id. Replaceable in tests.
    public var resolveOpen: (String) -> OpenTarget? = { name in
        let fm = FileManager.default
        let isFolder: (String) -> Bool = { p in
            var dir: ObjCBool = false
            return fm.fileExists(atPath: p, isDirectory: &dir) && dir.boolValue && !NSWorkspace.shared.isFilePackage(atPath: p)
        }
        if let t = OpenTarget.resolve(name, home: fm.homeDirectoryForCurrentUser.path, isFolder: isFolder,
                                      list: { (try? fm.contentsOfDirectory(atPath: $0)) ?? [] }) {
            return t
        }
        if !name.hasPrefix("/"), !name.hasPrefix("~"), let url = Apps.find(name)?.bundleURL { return .app(path: url.path) }
        return ApplicationNames.installed(name)
    }

    /// Opens the app (NSWorkspace) or the folder (in Finder). `activate`:
    /// bring it forward (drive); background opens without taking focus.
    /// Returns an error string or nil. Replaceable in tests.
    public var performOpen: (OpenTarget, Bool) -> String? = { target, activate in
        let ws = NSWorkspace.shared
        let cfg = NSWorkspace.OpenConfiguration()
        cfg.activates = activate
        let done = DispatchSemaphore(value: 0)
        var failed = false
        switch target {
        case .link(let url, let browser):
            if let browser {
                ws.open([url], withApplicationAt: browser, configuration: cfg) { _, e in
                    failed = e != nil
                    done.signal()
                }
            } else {
                ws.open(url, configuration: cfg) { _, e in
                    failed = e != nil
                    done.signal()
                }
            }
        case .app(let path):
            ws.openApplication(at: URL(fileURLWithPath: path), configuration: cfg) { _, e in
                failed = e != nil
                done.signal()
            }
        case .folder(let path):
            // Finder, never the folder's default handler: a folder only ever shows in Finder.
            guard let finder = ws.urlForApplication(withBundleIdentifier: "com.apple.finder") else { return "open_failed" }
            ws.open([URL(fileURLWithPath: path, isDirectory: true)], withApplicationAt: finder, configuration: cfg) { _, e in
                failed = e != nil
                done.signal()
            }
        }
        if done.wait(timeout: .now() + 5) == .timedOut { return "open_timeout" }
        return failed ? "open_failed" : nil
    }

    /// Set by the session. Missing capture identity must never select a default browser.
    public var targetBrowser: () -> URL? = { nil }
    public var defaultHandler: (URL) -> URL? = { NSWorkspace.shared.urlForApplication(toOpen: $0) }

    /// With a target app, `open` may only bring that app forward.
    func isTargetApp(_ path: String) -> Bool {
        guard let t = targetApp?.lowercased() else { return true }
        let url = URL(fileURLWithPath: path).standardizedFileURL
        if let running = Apps.find(t)?.bundleURL?.standardizedFileURL, running == url { return true }
        if url.deletingPathExtension().lastPathComponent.lowercased() == t { return true }
        return Bundle(url: url)?.bundleIdentifier?.lowercased() == t
    }

    /// `open "name"`: no input events. Dry-run resolves and reports only.
    /// Background opens without bringing anything forward; drive brings it
    /// forward. A session with a target app opens only that app. Drive
    /// reports only the opened app's display name for verification.
    /// `activate`: Background brings an app or folder forward too (never a link).
    func open(_ name: String, activate: Bool = false) -> ExecOutcome {
        func fail(_ why: String) -> ExecOutcome { ExecOutcome(ok: false, error: why, via: "none") }
        // execute() refuses this first in Guide; kept here too so no path opens an app.
        if mode == .guide { return fail(Self.guideRefusal) }
        let target: OpenTarget
        do {
            if let url = try OpenTarget.linkURL(name) {
                var browser: URL?
                if targetApp != nil {
                    guard url.scheme?.lowercased() != "mailto", let app = targetBrowser() else {
                        return fail("off_target_app")
                    }
                    browser = app
                }
                target = .link(url: url, browser: browser)
            } else {
                guard let resolved = resolveOpen(name) else { return fail("open_not_found") }
                target = resolved
            }
        } catch let error as OpenTarget.LinkError {
            return fail(error.rawValue)
        } catch {
            return fail("open_invalid_url")
        }
        let kind: String
        switch target {
        case .link(let url, _):
            kind = url.scheme?.lowercased() == "mailto" ? "draft" : "url"
        case .app(let path):
            kind = "app"
            if !isTargetApp(path) { return fail("off_target_app") }
        case .folder:
            kind = "folder"
            if targetApp != nil { return fail("off_target_app") }
        }
        if mode == .dryRun {
            return ExecOutcome(ok: true, via: "dry-run", postedAt: clock.now(), observed: ["open": kind])
        }
        let t = clock.now()
        let forward = mode == .drive || (mode == .background && activate && kind != "url" && kind != "draft")
        if let err = performOpen(target, forward) { return fail(err) }
        switch target {
        case .app(let path): noteOpened(path)
        case .link(let url, let browser): noteOpened((browser ?? defaultHandler(url))?.path)
        case .folder: break
        }
        // Background opens without bringing the app forward, so nothing says
        // where the next keys go: a `press cmd+l` straight after `open
        // "Safari"` came back as no_target_app, or went to the app used before.
        // The app just opened is now the one that receives pointless commands
        // (keys, typing) until a click names another.
        if mode == .background, held.isEmpty {
            launchingPath = nil
            switch target {
            case .app(let path):
                // NSWorkspace's list of running apps catches up on the main
                // run loop, after the launch completes: an app that was not
                // running can be missing from it here. Keys then went to the
                // app in front ("open calculator and add 2 and 2" typed into
                // Finder, public benchmark). Its keys wait for it instead.
                if let pid = runningPID(path) {
                    lastPID = pid
                } else {
                    lastPID = nil
                    launchingPath = path
                }
            case .link(let url, let browser):
                // A following key must not go to the app used before the link.
                lastPID = (browser ?? defaultHandler(url)).flatMap { runningPID($0.path) }
            case .folder: break
            }
        }
        var observed = ["open": kind]
        // Brought forward (Drive, or a Background `activate`): name the app,
        // so the brain can check it is in front under a translated name.
        if forward, case .app(let path) = target, let pid = runningPID(path),
           let app = NSRunningApplication(processIdentifier: pid), app.bundleURL?.path == path {
            observed["opened_app"] = app.localizedName
        }
        return ExecOutcome(ok: true, via: "workspace", postedAt: t, observed: observed)
    }

    // MARK: - copy X Y W H

    /// Largest picture accepted for the clipboard (a full 1280 px frame as PNG is well under this).
    public static let maxClipboardPNG = 12 * 1024 * 1024

    /// Puts PNG data on the general pasteboard. Replaceable in tests.
    public var writeClipboard: (Data) -> Bool = { png in
        guard NSImage(data: png) != nil else { return false }
        let pb = NSPasteboard.general
        pb.clearContents()
        return pb.setData(png, forType: .png)
    }

    /// `copy X Y W H`: the picture the brain sent with the command goes to the
    /// clipboard. No input events. Dry-run reports only; Guide refuses.
    public func copyPicture(_ png: Data?) -> ExecOutcome {
        func fail(_ why: String) -> ExecOutcome { ExecOutcome(ok: false, error: why, via: "none") }
        if mode == .guide { return fail(Self.guideRefusal) }
        guard let png, !png.isEmpty, png.count <= Self.maxClipboardPNG,
              png.starts(with: [0x89, 0x50, 0x4E, 0x47]) else { return fail("bad_command: copy came without a picture") }
        if mode == .dryRun {
            return ExecOutcome(ok: true, via: "dry-run", postedAt: clock.now(), observed: ["copied": "picture"])
        }
        let t = clock.now()
        guard writeClipboard(png) else { return fail("copy_failed") }
        return ExecOutcome(ok: true, via: "clipboard", postedAt: t, observed: ["copied": "picture"])
    }

    /// The running process for an app bundle path. Replaceable in tests.
    public var runningPID: (String) -> pid_t? = { path in
        let url = URL(fileURLWithPath: path).standardizedFileURL
        return NSWorkspace.shared.runningApplications.first { $0.bundleURL?.standardizedFileURL == url }?.processIdentifier
    }

    /// The app a Background `open` launched that was not in the running list
    /// yet (bundle path); nil once found, or after a click names another app.
    public private(set) var launchingPath: String?
    /// How long a key line waits for that app to appear. Replaceable in tests.
    public var launchWait: TimeInterval = 2.0

    /// `runningPID(path)`, asked again every 50 ms for up to `launchWait`.
    func waitRunning(_ path: String) -> pid_t? {
        let deadline = Date().addingTimeInterval(launchWait)
        while true {
            if let pid = runningPID(path) { return pid }
            if Date() >= deadline { return nil }
            usleep(50_000)
        }
    }

    // MARK: element commands (press #N, type #N "...", focus #N)

    /// Act on an element of an `ax.elements` table. Refuses an element that
    /// is not in the target app (`off_target_element`) and one whose role,
    /// name or frame changed since the table was sent (`stale_target`).
    /// Dry-run only re-reads it. Otherwise the AX action comes first; when the
    /// element has none, the command falls back to a click or typed keys at
    /// the element (the same path, and checks, as pixel commands).
    /// `axOnly` (the brain's fast safety path): never fall back to a click or
    /// typed keys at the element's centre when AX focus or press fails;
    /// refuse with `ax_focus_failed` instead, so the brain checks the line
    /// the normal way before it is sent again.
    /// The app element tables are read from and element lines act in: the
    /// target app. With the whole screen shared and no target app, the app
    /// commands go to: in Background and dry-run the app the last command
    /// went to while it runs, else the app in front; in Drive and Guide the
    /// app in front. Never Freefall, so with Freefall in front there is none.
    public func elementApp() -> pid_t? {
        if let name = targetApp { return Apps.find(name)?.processIdentifier }
        if mode == .background || mode == .dryRun, let last = lastPID, last != ownPID, isRunning(last) { return last }
        guard let f = frontmostPID(), f != ownPID else { return nil }
        return f
    }
    /// Bundle paths of the apps an `open` line opened (a link: its browser)
    /// since the task began: with the app the user named, the task's target
    /// apps, the only ones whose covered elements a whole-screen table lists.
    /// Written on the executor's queue, read on the main thread.
    private let openedLock = NSLock()
    private var opened: Set<String> = []
    public var openedApps: Set<String> {
        openedLock.lock()
        defer { openedLock.unlock() }
        return opened
    }
    func noteOpened(_ path: String?) {
        guard let path else { return }
        openedLock.lock()
        opened.insert(path)
        openedLock.unlock()
    }
    /// A new task: no app was opened for it yet.
    public func resetOpenedApps() {
        openedLock.lock()
        opened.removeAll()
        openedLock.unlock()
    }
    /// The process still runs. Replaceable in tests.
    public var isRunning: (pid_t) -> Bool = { NSRunningApplication(processIdentifier: $0).map { !$0.isTerminated } ?? false }
    /// The app whose window is on top at a global point (Freefall's own
    /// windows left out). Replaceable in tests.
    public var topPID: (CGPoint) -> pid_t? = { Apps.pidAt($0, excluding: [ProcessInfo.processInfo.processIdentifier]) }
    /// The whole screen is shared and the element's app is under another
    /// app's window at its centre: a click there would land in that app.
    /// The other app is never named to the brain.
    static let coveredByWindow = "covered_by_window: another app's window is over that element, so nothing was clicked"
    /// With no target app, another app's window is on top at `p`. A point
    /// with no window on top is not covered.
    static func covered(at p: CGPoint, pid: pid_t, hasTarget: Bool, top: (CGPoint) -> pid_t?) -> Bool {
        guard !hasTarget, let owner = top(p) else { return false }
        return owner != pid
    }

    public func executeElement(_ cmd: Command, node: AXNode, expected: ElementSnapshot, mapping: Mapping?,
                               axOnly: Bool = false, confirmed: Bool = false) -> ExecOutcome {
        injected.begin()
        defer { injected.end() }
        let selection = selectedAll
        selectedAll = nil
        func fail(_ why: String, _ detail: String? = nil) -> ExecOutcome {
            ExecOutcome(ok: false, error: why, via: "none", observed: detail.map { ["detail": $0] } ?? [:])
        }
        if mode == .guide && !cmd.isGuideSafe { return fail(Self.guideRefusal) }
        // With no target app the table is that of elementApp(): an element
        // from another app (the app commands go to changed) is refused.
        guard let pid = elementApp() else { return fail("no_target_app") }
        guard expected.pid == pid, node.pid == pid else { return fail("off_target_element") }
        let now = ElementReader.snapshot(node)
        if let why = ElementCheck.changed(expected, now) { return fail("stale_target", why) }
        guard let now else { return fail("stale_target", "element gone") }
        let center = now.center.map { CGPoint(x: $0.x, y: $0.y) }
        if cmd.isShow {
            // Re-read and checked like any element line; then only shown.
            var out = ExecOutcome(ok: true, via: "overlay", postedAt: clock.now(), observed: node.summary, cursor: center)
            if now.frame.count == 4 { out.area = CGRect(x: now.frame[0], y: now.frame[1], width: now.frame[2], height: now.frame[3]) }
            return out
        }
        if case .focusElement = cmd {} else if !now.enabled { return fail("element_disabled") }
        if mode == .dryRun {
            return ExecOutcome(ok: true, via: "dry-run", postedAt: clock.now(), observed: node.summary, cursor: center)
        }
        if !held.isEmpty && lastPID != pid {
            releaseAll()
            return fail("target_changed")
        }
        lastPID = pid
        let app = AXNode.application(pid: pid)
        let t = clock.now()

        var focusedNode = false
        func focus() -> Bool {
            guard node.set(kAXFocusedAttribute, kCFBooleanTrue) else { return false }
            lastFocused = node
            focusedNode = true
            return true
        }
        // The pixel path at the element's centre, for elements without the AX action.
        func atCenter(_ c: Command) -> ExecOutcome {
            if axOnly { return Self.axFocusFailed }
            guard let p = center, let m = mapping, let shot = m.toShot(Double(p.x), Double(p.y)) else {
                return fail("no_frame_mapping")
            }
            // With no target app a click at a point goes to the app on top
            // there, which may not be the element's.
            if Self.covered(at: p, pid: pid, hasTarget: targetApp != nil, top: topPID) { return fail(Self.coveredByWindow) }
            switch c {
            case .click: return execute(.click(x: shot.x, y: shot.y, button: .left, count: 1), mapping: m)
            default: return execute(c, mapping: m)
            }
        }

        switch cmd {
        case .pressElement:
            if node.isText {
                if focus() { return ExecOutcome(ok: true, via: "ax-focus", postedAt: t, observed: node.summary, cursor: center) }
            } else if node.actions.contains(kAXPressAction), node.perform(kAXPressAction) {
                return ExecOutcome(ok: true, via: "ax-press", postedAt: t, observed: node.summary, cursor: center)
            }
            return atCenter(.click(x: 0, y: 0, button: .left, count: 1))
        case .focusElement:
            if focus() { return ExecOutcome(ok: true, via: "ax-focus", postedAt: t, observed: node.summary, cursor: center) }
            return atCenter(.click(x: 0, y: 0, button: .left, count: 1))
        case .typeElement(_, let text):
            if !confirmed, Self.mayBeSecure(node) { return Self.secureFieldRefusal }
            if let selection {
                var out = replaceSelection(selection, text: text, pid: pid, requested: node, planned: [])
                if out.ok { out.cursor = center }
                return out
            }
            var out = typeIntoElement(text, pid: pid, mapping: mapping, focus: focus, axOnly: axOnly,
                                      axInsert: {
                                          // The field took AX focus: insert into it first. What the
                                          // app reports focused (a combo box's inner field) only
                                          // while that sits with the field, never a dialog's own field.
                                          if focusedNode, node.isText,
                                             let inserted = self.axType(text, field: AXTextField(node), planned: []) { return inserted }
                                          guard AXSearch.fieldFocus(node, app: app) == .inField else { return nil }
                                          return self.axType(text, app: app, planned: [])
                                      },
                                      clickCenter: { atCenter(.click(x: 0, y: 0, button: .left, count: 1)) },
                                      fieldFocus: { AXSearch.fieldFocus(node, app: app) })
            if out.ok { out.cursor = center }
            return out
        default:
            return fail("bad_command: not an element command")
        }
    }

    /// Typing, or Return or Space, into a password field without the user's
    /// yes on that line. Nothing is posted; the brain asks and sends the line
    /// again with `confirmed`.
    public static let secureFieldRefusal = ExecOutcome(ok: false, error: "secure_field", via: "none",
                                                       observed: ["detail": "the focused field is a password field or could not be read; nothing was posted"])

    /// Lines that put keys into the focused field: typing, Return with any
    /// modifiers (Cmd+Return can submit a form too), and Space with Shift at
    /// most, pressed or held (Space presses what has focus; Cmd+Space and
    /// Control+Space are system shortcuts, checked by the brain's gate).
    static func goesToFocusedField(_ cmd: Command) -> Bool {
        func name(_ key: String) -> String { Keys.normalize(key) ?? key }
        switch cmd {
        case .type: return true
        case .press(let keys):
            let names = keys.map(name)
            return names.contains("return") || (names.contains("space") && names.allSatisfy { $0 == "space" || $0 == "shift" })
        case .hold(let key): return ["return", "space"].contains(name(key))
        default: return false
        }
    }

    /// Whether those keys may land in a password field: the focused element
    /// of the app keys go to (the target app in Background, the frontmost
    /// app in Drive) is one or cannot be read, or the last background click
    /// focused one. Only the role is read, never a value.
    /// Replaceable in tests.
    public lazy var typesIntoSecureField: () -> Bool = { [unowned self] in self.focusIsSecure() }

    func focusIsSecure() -> Bool {
        let pid: pid_t? = mode == .drive ? (targetApp.flatMap { Apps.find($0)?.processIdentifier } ?? frontmostPID())
                                         : targetPID(at: nil)
        let lastSecure = pid.map { p in lastFocused.map { $0.pid == p && $0.isSecure } ?? false } ?? false
        return Self.secureOrUnread(pid: pid, lastSecure: lastSecure, read: { p in
            SecureFieldMask.enableManualAccessibility(pid: p)  // Electron apps list their fields only then
            return SecureFieldMask.focusedField(.app(p), Self.focusAX)
        }, pageClean: { SecureFieldMask.checkRememberedPage($0) == .clean })
    }

    /// The capture's AX reads with the executor's longer timeout (0.2 s):
    /// a read that times out refuses, so a slow app should get the time.
    static let focusAX: SecureFieldMask.AXOps<AXUIElement> = {
        var ax = SecureFieldMask.liveAX
        ax.setTimeout = { AXUIElementSetMessagingTimeout($0, 0.2) }
        return ax
    }()

    /// Fails closed (found in review): only a read that
    /// finds the focus on a field that is not a password field, or nothing
    /// focused, lets keys go without a yes. No app to read, an AX error or
    /// timeout, a page that does not say where its focus is, or a password
    /// field without bounds all count as a password field.
    ///
    /// A web page that does not say where its focus is counts as clean only
    /// when a check of that whole page finds no password field in it (the
    /// frame mask's own check, `SecureFieldMask.checkPage`). A review
    /// of this rule found Space and Return on a page body asking twice per
    /// message. A page whose content is hidden still refuses.
    static func secureOrUnread(pid: pid_t?, lastSecure: Bool,
                               read: (pid_t) -> SecureFieldMask.FocusedField,
                               pageClean: (Int) -> Bool = { _ in false }) -> Bool {
        guard let pid else { return true }
        if lastSecure { return true }
        switch read(pid) {
        case .none: return false
        case .webArea(let page): return !pageClean(page)
        default: return true
        }
    }

    /// The same for an element of the table (`type #N`): a password field,
    /// or one whose role cannot be read.
    static func mayBeSecure(_ node: AXNode) -> Bool {
        let ax = focusAX
        ax.setTimeout(node.element)
        return SecureFieldMask.classify(focus: .value(node.element), role: ax.role, subrole: ax.subrole,
                                        frame: ax.frame) != .none
    }

    /// `type #N`: focus the field (or click it), insert the text through AX,
    /// else fall back to key events. In drive mode key events go to the
    /// system, that is to the frontmost app, and AX focus does not bring the
    /// target forward, so the fallback runs only while the target is
    /// frontmost: if it is not, the element's centre is clicked (the pixel
    /// path, with its window checks) and the target must then be frontmost,
    /// otherwise nothing is typed (`off_target_element`). Background mode
    /// posts keys to the target's pid, so it needs no such check.
    /// `axOnly`: no click at the centre; a field that refuses AX focus, or a
    /// drive-mode target that is not frontmost, refuses with `ax_focus_failed`.
    static let axFocusFailed = ExecOutcome(ok: false, error: "ax_focus_failed", via: "none",
                                           observed: ["detail": "the field refused AX focus; nothing was clicked or typed"])

    static let focusLeftFieldRefusal = ExecOutcome(
        ok: false, error: "stale_target", via: "none",
        observed: ["detail": "focus is in a sheet, dialog or menu outside the field; nothing was typed"])

    /// Key events go to whatever has focus. `fieldFocus` says where that is
    /// (`FocusGuard.fieldFocus`). In a sheet, dialog or menu outside the
    /// field (a modal dialog that kept focus on its default button while AX
    /// focus on the field behind it was accepted) nothing is typed
    /// (`stale_target`). In another ordinary window of the app the field is
    /// clicked once to bring its window forward, then checked again.
    func typeIntoElement(_ text: String, pid: pid_t, mapping: Mapping?, focus: () -> Bool, axOnly: Bool = false,
                         axInsert: () -> ExecOutcome?, clickCenter: () -> ExecOutcome,
                         fieldFocus: () -> FocusGuard<AXContainer>.FieldFocus = { .inField }) -> ExecOutcome {
        var clicked = false
        if !focus() {
            if axOnly { return Self.axFocusFailed }
            let c = clickCenter()
            guard c.ok else { return c }
            clicked = true
        }
        if let out = axInsert() { return out }
        if mode == .drive && frontmostPID() != pid {
            if !clicked {
                if axOnly { return Self.axFocusFailed }
                let c = clickCenter()
                guard c.ok else { return c }
            }
            guard waitFrontmost(pid) else {
                return ExecOutcome(ok: false, error: "off_target_element", via: "none",
                                   observed: ["detail": "target app is not frontmost; keys would reach another app"])
            }
        }
        switch fieldFocus() {
        case .inField: break
        case .blocked: return Self.focusLeftFieldRefusal
        case .otherWindow:
            if clicked || axOnly { return Self.focusLeftFieldRefusal }
            let c = clickCenter()
            guard c.ok else { return c }
            guard fieldFocus() == .inField else { return Self.focusLeftFieldRefusal }
        }
        let prevPreferAX = preferAX
        preferAX = false
        defer { preferAX = prevPreferAX }
        return execute(.type(text: text), mapping: mapping)  // keys to the focused field
    }

    /// Private Drive: the first press on a window of an app that is not in
    /// front only brings the app forward; many apps (Chrome) drop the click
    /// itself, and it would still be reported as done. So the shared app comes
    /// to the front first. Returns the error when nothing may be pressed: it
    /// did not come, or another of its windows now lies under the point
    /// (`stale_target`: the brain looks again and retries).
    func frontBeforePress(_ press: OSEvent) -> String? {
        guard let target = keyTarget(), frontmostPID() != target.pid else { return nil }
        let pointer = pointerLocation()
        let at = CGPoint(x: press.x ?? pointer.x, y: press.y ?? pointer.y)
        let window = windowUnder(target.pid, at)
        guard comesToFront(target) else { return Self.pressOffTarget }
        guard windowUnder(target.pid, at) == window, let stack = windowStack(),
              CaptureSource.offTarget([press], stack: stack, pointer: pointer) == nil else { return "stale_target" }
        return nil
    }

    /// True once the bound process is the frontmost app, asking macOS to
    /// bring it there if it is not.
    func comesToFront(_ target: ProcessIdentity) -> Bool {
        guard targetAlive(target) else { return false }
        if frontmostPID() == target.pid { return true }
        bringForward(target.pid)
        return waitFrontmost(target.pid) && targetAlive(target)
    }

    func waitFrontmost(_ pid: pid_t) -> Bool {
        let deadline = Date().addingTimeInterval(frontmostWait)
        while true {
            if frontmostPID() == pid { return true }
            if !(Date() < deadline) { return false }  // `<` only: see #1167
            usleep(20_000)
        }
    }

    // MARK: - Stop

    /// Release every held key and button. Returns the names released
    /// (for `computer.input.nack.released`).
    @discardableResult
    public func releaseAll() -> [String] {
        selectedAll = nil
        let names = held.names
        guard !names.isEmpty else { return [] }
        // Esc twice, a takeover, a closed connection or a crash: the button
        // goes back to where it went down before it is let go.
        let evs = EventPlanner.releaseAll(&held, at: pressedAt.map { (x: Double($0.x), y: Double($0.y)) })
        pressedAt = nil
        switch mode {
        case .dryRun, .guide: break
        case .drive:
            // Private Drive posted keys to the shared app: release them there.
            let keys: PostTarget = keyPID.map { .process($0) } ?? .system
            for e in evs { try? poster.post(e, to: Self.isKey(e) ? keys : .system) }
        case .background:
            if let pid = lastPID { for e in evs { try? poster.post(e, to: .process(pid)) } }
        }
        return names
    }
}

/// The real WindowServer process, found once by its executable path
/// (proc_pidpath), never by the name a process gives itself.
enum WindowServerProcess {
    static let executable = "/System/Library/PrivateFrameworks/SkyLight.framework/Resources/WindowServer"
    /// nil when it cannot be found: then no window is taken for the pointer.
    static let pid: pid_t? = find()

    /// The first process running this executable (real paths compared).
    static func find(_ executable: String = executable) -> pid_t? {
        guard let want = realPath(executable) else { return nil }
        let count = proc_listallpids(nil, 0)
        guard count > 0 else { return nil }
        var pids = [pid_t](repeating: 0, count: Int(count) + 64)
        let got = pids.withUnsafeMutableBytes { proc_listallpids($0.baseAddress, Int32($0.count)) }
        guard got > 0 else { return nil }
        var buf = [CChar](repeating: 0, count: 4 * Int(MAXPATHLEN))  // PROC_PIDPATHINFO_MAXSIZE
        for p in pids.prefix(Int(got)) where p > 0 {
            if proc_pidpath(p, &buf, UInt32(buf.count)) > 0, realPath(String(cString: buf)) == want { return p }
        }
        return nil
    }

    static func realPath(_ path: String) -> String? {
        guard let r = realpath(path, nil) else { return nil }
        defer { free(r) }
        return String(cString: r)
    }
}

/// The real Dock process, by its executable path like `WindowServerProcess`.
/// The Dock restarts (killall Dock, a crash) under a new pid, so the cached
/// pid is checked against the path on every use and found again when it moved.
enum DockProcess {
    static let executable = "/System/Library/CoreServices/Dock.app/Contents/MacOS/Dock"
    private static let lock = NSLock()
    nonisolated(unsafe) private static var cached: pid_t?

    /// This login session's Dock (another user's Dock under fast user
    /// switching is not ours). nil when it cannot be found: then the Dock's
    /// rows are left as they are.
    static func pid() -> pid_t? {
        lock.lock()
        defer { lock.unlock() }
        if let p = cached, isDock(p) { return p }
        cached = NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.dock")
            .map(\.processIdentifier).first(where: isDock)
        return cached
    }

    static func isDock(_ p: pid_t) -> Bool {
        var buf = [CChar](repeating: 0, count: 4 * Int(MAXPATHLEN))
        guard proc_pidpath(p, &buf, UInt32(buf.count)) > 0 else { return false }
        return WindowServerProcess.realPath(String(cString: buf)) == WindowServerProcess.realPath(executable)
    }

    /// The Dock's bar as Accessibility shows it: the frames of its lists, in
    /// Quartz global points. nil (the Dock's row then keeps blocking) when it
    /// cannot be read, when the Dock shows anything but lists (Mission
    /// Control, App Exposé, a folder stack), or when it shows none.
    static func bar(pid: pid_t) -> [CGRect]? {
        let app = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(app, 0.1)
        var children: CFTypeRef?
        guard AXUIElementCopyAttributeValue(app, kAXChildrenAttribute as CFString, &children) == .success,
              let list = children as? [AXUIElement], !list.isEmpty else { return nil }
        var out: [CGRect] = []
        for el in list {
            AXUIElementSetMessagingTimeout(el, 0.1)
            let node = AXNode(el)
            guard node.role == "AXList", let f = node.frame else { return nil }
            out.append(f)
        }
        return out
    }

    /// What of the Dock blocks a click: the band from the bar's display edge
    /// to twice the bar's depth (magnified icons grow out of the bar), the
    /// whole length of that edge. nil when the bar is not wholly on one
    /// display (an autohidden Dock, a bar being moved): the row then blocks.
    static func band(_ bar: [CGRect], displays: [CGRect]) -> [CGRect]? {
        guard let first = bar.first else { return nil }
        let u = bar.dropFirst().reduce(first) { $0.union($1) }
        guard u.width > 0, u.height > 0,
              let d = displays.first(where: { $0.insetBy(dx: -1, dy: -1).contains(u) }) else { return nil }
        if u.width >= u.height {  // along the bottom
            let top = max(d.minY, u.minY - u.height)
            return [CGRect(x: d.minX, y: top, width: d.width, height: d.maxY - top)]
        }
        if u.midX < d.midX {  // on the left
            let right = min(d.maxX, u.maxX + u.width)
            return [CGRect(x: d.minX, y: d.minY, width: right - d.minX, height: d.height)]
        }
        let left = max(d.minX, u.minX - u.width)  // on the right
        return [CGRect(x: left, y: d.minY, width: d.maxX - left, height: d.height)]
    }
}
