import AVFoundation
import AppKit
import FreefallCore

extension AXNode: ContextNode {}

/// One AX element compared by identity (CFEqual): the container a focus
/// read found, for `FocusGuard`.
public struct AXContainer: Equatable, @unchecked Sendable {
    public let element: AXUIElement
    public init(_ element: AXUIElement) { self.element = element }
    public static func == (a: AXContainer, b: AXContainer) -> Bool { CFEqual(a.element, b.element) }
}

/// An open menu as a focus read saw it: the menu, and each item's name and
/// frame (Quartz global points). The open-menu stale check compares the item
/// under a click's point now with the one there on the line's frame.
public struct MenuSnapshot: Equatable, @unchecked Sendable {
    public struct Item: Equatable, Sendable {
        public var title: String
        public var frame: CGRect
        public init(title: String, frame: CGRect) { self.title = title; self.frame = frame }
    }
    public let menu: AXContainer
    public let items: [Item]
    public init(menu: AXContainer, items: [Item]) { self.menu = menu; self.items = items }

    /// The name of the item whose frame holds `p`, if one does.
    public func title(at p: CGPoint) -> String? { items.first(where: { $0.frame.contains(p) })?.title }
}

/// Answers `ax.query`: the actionable elements of the target app (or, only
/// in a session without a target, the frontmost app) with their frames in
/// screenshot pixels. The brain matches spoken targets ("the search field",
/// "the second result") against these before it pays for a grounding model.
public enum AXSearch {
    static let roles: Set<String> = AXNode.textRoles.union(AXNode.pressRoles).union([
        "AXStaticText", "AXCell", "AXRow", "AXImage", "AXLink", "AXDisclosureTriangle",
    ])

    /// The app AX may read. With a target set, only that target: the process
    /// instance the capture is bound to (pid plus start time) when there is
    /// one, else the target by name, bundle id or pid; nil when it is not
    /// running. Never another app then, not even the frontmost one. Only a
    /// session without a target falls back to the frontmost app.
    public static func app(target: String?, bound: ProcessIdentity? = nil) -> NSRunningApplication? {
        if let t = target {
            if let b = bound {
                guard ProcessIdentity.stillBound(b, current: ProcessIdentity.of(b.pid)) else { return nil }
                return NSRunningApplication(processIdentifier: b.pid)
            }
            return ScreenCapturer.targetProcess(t)
        }
        let own = ProcessInfo.processInfo.processIdentifier
        if let f = Apps.frontmost, f.processIdentifier != own { return f }
        return nil
    }

    /// Password fields (NSSecureTextField reports role AXTextField with
    /// subrole AXSecureTextField) are listed by role and frame only, so their
    /// names and values never leave.
    public static func isSecure(role: String, subrole: String) -> Bool {
        ElementContext.isSecure(role: role, subrole: subrole)
    }

    /// The role the brain sees. A search field is a text field with subrole
    /// AXSearchField and is reported as AXSearchField: the safety gate lets
    /// Return there search without asking, and never trusts a field's label
    /// for that ("Email address" is a form field).
    public static func reportedRole(role: String, subrole: String) -> String {
        role == "AXTextField" && subrole == "AXSearchField" ? "AXSearchField" : role
    }

    public static func elements(of a: NSRunningApplication?, mapping: Mapping?, limit: Int = 300, maxNodes: Int = 4000) -> (String?, [AXElementInfo]) {
        let (name, found) = collect(of: a, mapping: mapping, limit: limit, maxNodes: maxNodes)
        return (name, found.map(\.1))
    }

    /// The walk behind `elements` and the element table (`ElementReader`):
    /// each listed element with its AX handle.
    static func collect(of a: NSRunningApplication?, mapping: Mapping?, limit: Int, maxNodes: Int) -> (String?, [(AXNode, AXElementInfo)]) {
        guard let a, let m = mapping else { return (nil, []) }
        let root = AXNode.application(pid: a.processIdentifier)
        var out: [(AXNode, AXElementInfo)] = []
        let windows = root.allWindows
        // Open menus, popovers, sheets and dialogs are walked first, so the
        // node and element caps never cut them for controls behind them.
        // Only this app's tree: the same root, the same secure-field rule.
        let transient = transientRoots(root, windows: windows)
        // Each node with the nearest named ancestor and the dialog text it
        // inherits (ElementContext), for the brain's safety gate, and the
        // open container it sits in (`layer`).
        // The last field is true only for an open container's own entry.
        var stack: [(AXNode, String, String, String?, Bool)] = windows.map { ($0, "", "", nil, false) }
        // An open container starts with the dialog text of the dialog it sits
        // in (a popover in a "Delete account?" dialog window), as it would
        // have had walked from its window: the gate reads it.
        stack += transient.reversed().map { ($0.node, "", ElementContext.inheritedDialogText($0.node), $0.layer, true) }
        var seen = 0
        while let (n, ancestor, dialog, inherited, isRoot) = stack.popLast(), seen < maxNodes, out.count < limit {
            seen += 1
            // An open container is walked once, from its own entry: not again
            // from its window, nor from a dialog window it sits in (a popover
            // or sheet inside a dialog).
            if !isRoot, transient.contains(where: { CFEqual($0.node.element, n.element) }) { continue }
            // Two batched reads per node (NodeRead), not one per attribute.
            let read = NodeRead(n, listed: { roles.contains($0) }, walk: { !AXNode.textRoles.contains($0) })
            let role = read.role, subrole = read.subrole
            if read.isSecure {
                // Listed by role and frame only (never a name or value), so
                // the brain's gate can tell a click or typing lands in a
                // password field; nothing under it is walked.
                if let f = read.frame, f.width > 1, f.height > 1, let r = shotRect(f, m) {
                    out.append((n, AXElementInfo(role: "AXSecureTextField", x: r.x, y: r.y, w: r.w, h: r.h)))
                }
                continue
            }
            let layer = ElementContext.layer(role: role, subrole: subrole) ?? inherited
            let title = read.title, label = read.label
            if roles.contains(role), let f = read.frame, f.width > 1, f.height > 1, let r = shotRect(f, m) {
                let id = read.identifier
                let placeholder = read.placeholder
                let help = String(read.help.prefix(ElementContext.nameLimit))
                let value = String((read.value ?? "").prefix(120))
                let named = !(title.isEmpty && label.isEmpty && id.isEmpty && placeholder.isEmpty && value.isEmpty)
                if named || ElementContext.listsUnnamed(pressable: AXNode.pressRoles.contains(role), help: help, ancestor: ancestor) {
                    let unnamed = title.isEmpty && label.isEmpty && placeholder.isEmpty && help.isEmpty && id.isEmpty
                    out.append((n, AXElementInfo(role: reportedRole(role: role, subrole: subrole), title: title.nilIfEmpty, label: label.nilIfEmpty, placeholder: placeholder.nilIfEmpty,
                                                 id: id.nilIfEmpty, value: value.nilIfEmpty,
                                                 x: r.x, y: r.y, w: r.w, h: r.h,
                                                 help: help.nilIfEmpty, ancestor: unnamed ? ancestor.nilIfEmpty : nil,
                                                 dialog: dialog.nilIfEmpty, layer: layer)))
                }
            }
            // Text fields and buttons rarely hold more actionable children.
            if !AXNode.textRoles.contains(role) {
                let own = title.isEmpty ? label : title
                let childAncestor = ElementContext.ancestor(role: role, ownName: own, inherited: ancestor)
                let childDialog = ElementContext.isDialog(role: role, subrole: subrole, title: own) ? dialogText(n, title: own) : dialog
                stack.append(contentsOf: read.children.reversed().map { ($0, childAncestor, childDialog, layer, false) })
            }
        }
        return (a.localizedName, out)
    }

    /// An AX frame (global points) in screenshot pixels, clipped to the
    /// display; nil when its top-left is off the frame.
    static func shotRect(_ f: CGRect, _ m: Mapping) -> (x: Int, y: Int, w: Int, h: Int)? {
        guard let p0 = m.toShot(f.minX, f.minY),
              let p1 = m.toShot(min(f.maxX, m.display.x + m.display.widthPt - 0.5), min(f.maxY, m.display.y + m.display.heightPt - 0.5))
        else { return nil }
        return (p0.x, p0.y, max(1, p1.x - p0.x), max(1, p1.y - p0.y))
    }

    /// The app's open menus, popovers, sheets and dialogs, found cheaply
    /// (a few attribute reads, no tree walk): dialog windows, sheets and
    /// popovers directly in a window, menus and popovers hanging off the
    /// app (context and pop-up menus), the open menu of the menu bar, and
    /// the container the focused element sits in. Closed menus have no
    /// frame and are left out. Never another app: everything comes from `root`.
    static func transientRoots(_ root: AXNode, windows: [AXNode]) -> [(node: AXNode, layer: String)] {
        var out: [(node: AXNode, layer: String)] = []
        func add(_ n: AXNode) {
            guard let layer = ElementContext.layer(role: n.role, subrole: n.subrole) else { return }
            guard let f = n.frame, f.width > 1, f.height > 1 else { return }
            if out.contains(where: { CFEqual($0.node.element, n.element) }) { return }
            out.append((n, layer))
        }
        root.children.forEach(add)  // context and pop-up menus
        for w in windows {
            add(w)  // a dialog or alert window
            w.children.forEach(add)  // its sheet or popover
        }
        // An open menu bar menu hangs off its selected item.
        if let bar = root.node(kAXMenuBarAttribute) {
            for item in bar.children where (item.attr(kAXSelectedAttribute) as? Bool) == true { item.children.forEach(add) }
        }
        // Focus sits in what just opened (a menu item, a popover's field).
        var p = root.focused
        for _ in 0..<16 {
            guard let n = p else { break }
            let role = n.role
            if ElementContext.layer(role: role, subrole: n.subrole) != nil {
                add(n)
                break
            }
            if role == "AXApplication" || role == "AXWindow" { break }
            p = n.parent
        }
        return out
    }

    /// A dialog's title and the text in it (static texts, a bounded walk,
    /// never under a password field), for the gate: "Delete “Report 12”?
    /// This cannot be undone."
    static func dialogText(_ d: AXNode, title: String, maxNodes: Int = 80) -> String {
        ElementContext.dialogText(of: d, title: title, maxNodes: maxNodes)
    }

    /// The focused element of the app AX may read (`app(target:bound:)`):
    /// its role, name (title, description, placeholder, help, else its
    /// nearest named ancestor) and the dialog around it. Never a value.
    /// Call it off the main thread: an app that hangs answers late.
    public static func focus(of a: NSRunningApplication?) -> (role: String, title: String, context: String)? {
        guard let a else { return nil }
        let root = AXNode.application(pid: a.processIdentifier)
        AXUIElementSetMessagingTimeout(root.element, 0.1)
        guard let f = keyboardFocus(root) else { return nil }
        let role = isSecure(role: f.role, subrole: f.subrole) ? "AXSecureTextField" : reportedRole(role: f.role, subrole: f.subrole)
        var title = ElementContext.name(title: f.title, label: f.label, placeholder: f.string("AXPlaceholderValue") ?? "",
                                        help: f.string(kAXHelpAttribute) ?? "")
        var context = ""
        var p = f.parent
        var depth = 0
        while let n = p, depth < 12, n.role != "AXApplication" {
            depth += 1
            let own = n.title.isEmpty ? n.label : n.title
            if title.isEmpty, n.role != "AXWindow", !own.isEmpty { title = String(own.prefix(ElementContext.nameLimit)) }
            if context.isEmpty, ElementContext.isDialog(role: n.role, subrole: n.subrole, title: own) {
                context = dialogText(n, title: own)
            }
            if !title.isEmpty && !context.isEmpty { break }
            p = n.parent
        }
        return (role, title, context)
    }

    /// The sheet, dialog, menu, popover or window around the focused element
    /// of the app AX may read (`FocusGuard`): what Return or Space would land
    /// in. Off the main thread, like `focus(of:)`.
    public static func focusContainer(of a: NSRunningApplication?) -> AXContainer? {
        guard let a else { return nil }
        let root = AXNode.application(pid: a.processIdentifier)
        AXUIElementSetMessagingTimeout(root.element, 0.1)
        guard let f = timed(keyboardFocus(root)) else { return nil }
        return container(of: f).map { AXContainer($0.element) }
    }

    /// While keys go to the open menu of the app's focused pop-up button:
    /// the button's own container (its window or sheet), for
    /// `FocusGuard.allows(opener:)`. nil otherwise, and for an app-level
    /// menu (a context menu), which no read of the window could have shown.
    public static func focusOpener(of a: NSRunningApplication?) -> AXContainer? {
        guard let a else { return nil }
        let root = AXNode.application(pid: a.processIdentifier)
        AXUIElementSetMessagingTimeout(root.element, 0.1)
        guard let button = keyboardTarget(root)?.opener.flatMap({ timed($0) }) else { return nil }
        return container(of: button).map { AXContainer($0.element) }
    }

    /// What keys go to in the app: the highlighted item of an open menu when
    /// one is open (a pop-up button's list, a context menu), else the app's
    /// focused element. While a menu is open the keyboard moves its
    /// highlight and Return picks it, but the app still names the pop-up
    /// button as focused (real-119: after press down the report said
    /// AXPopUpButton "Theme", so the gate could not tell an open list from a
    /// closed button, where Return presses the window's default button).
    static func keyboardFocus(_ root: AXNode) -> AXNode? {
        keyboardTarget(root)?.focus
    }

    /// `keyboardFocus`, and the pop-up button whose open menu holds it
    /// (nil for the app's focused element and for an app-level menu).
    static func keyboardTarget(_ root: AXNode) -> (focus: AXNode, opener: AXNode?)? {
        let focused = root.focused
        let (menus, opener) = openMenus(root, focused: focused)
        let pick = menuSelection(Array(menus.prefix(4)), items: { Array($0.children.prefix(200)) }, role: { $0.role },
                                 selected: { ($0.attr(kAXSelectedAttribute) as? Bool) == true })
        if let pick { return (pick, opener) }
        return focused.map { ($0, nil) }
    }

    /// The app's open menus: those that hang off the app (a context menu),
    /// else the open menu of its focused pop-up button, with that button.
    static func openMenus(_ root: AXNode, focused: AXNode?) -> (menus: [AXNode], opener: AXNode?) {
        let menus = root.children.filter { $0.role == "AXMenu" }
        guard menus.isEmpty, let f = focused, Self.opensMenu.contains(f.role) else { return (menus, nil) }
        var own = f.children.filter { $0.role == "AXMenu" }
        if own.isEmpty, let m = menuOver(f) { own = [m] }
        return (own, f)
    }

    /// The app's open menu and each item's title and frame (global points),
    /// read with the focus: what a click at a point on a frame would have
    /// pressed. nil when no menu is open. At most `maxItems` items.
    public static func menuSnapshot(of a: NSRunningApplication?, maxItems: Int = 40) -> MenuSnapshot? {
        guard let a else { return nil }
        let root = AXNode.application(pid: a.processIdentifier)
        AXUIElementSetMessagingTimeout(root.element, 0.1)
        guard let menu = openMenus(root, focused: root.focused).menus.first.flatMap({ timed($0) }) else { return nil }
        let items: [MenuSnapshot.Item] = menu.children.prefix(maxItems).compactMap { c in
            guard let n = timed(c), n.role == "AXMenuItem", let f = n.frame else { return nil }
            return MenuSnapshot.Item(title: menuItemTitle(n), frame: f)
        }
        return MenuSnapshot(menu: AXContainer(menu.element), items: items)
    }

    /// A menu item's name as the stale check compares it: its title, else
    /// its description.
    static func menuItemTitle(_ n: AXNode) -> String { n.title.isEmpty ? n.label : n.title }

    /// Elements whose own menu opens under them.
    static let opensMenu: Set<String> = ["AXPopUpButton", "AXMenuButton", "AXComboBox"]

    /// The open menu of a pop-up button that AX lists under neither the app
    /// nor the button (Safari's `<select>` on a test Mac: the app's children
    /// stay [AXWindow, AXMenuBar] while it is open). A pop-up menu opens
    /// with its current item over the button, a pull-down list just below
    /// it, so a system-wide hit test there finds the menu while it is open
    /// and nothing of it when it is closed. Only the button's own app counts.
    static func menuOver(_ button: AXNode) -> AXNode? {
        guard let r = button.frame else { return nil }
        // The button's app answers its own hit test: Freefall's overlay,
        // while it takes mouse events (the pointer over a pill), would make
        // a system-wide one fail anywhere on the screen.
        let pid = button.pid
        let app = AXNode.application(pid: pid)
        AXUIElementSetMessagingTimeout(app.element, 0.1)
        return menuAt(menuProbePoints(r), hit: { p in app.element(at: p).flatMap { $0.pid == pid ? timed($0) : nil } },
                      parent: { timed($0.parent) }, role: { $0.role })
    }

    /// Where `menuOver` looks: the button's centre, then 8 points below it.
    static func menuProbePoints(_ r: CGRect) -> [CGPoint] {
        guard r.width > 0, r.height > 0 else { return [] }
        return [CGPoint(x: r.midX, y: r.midY), CGPoint(x: r.midX, y: r.maxY + 8)]
    }

    /// The first AXMenu that is the hit at one of `points` or up to three
    /// levels above it (an item's title or image is the hit).
    static func menuAt<N>(_ points: [CGPoint], hit: (CGPoint) -> N?, parent: (N) -> N?, role: (N) -> String) -> N? {
        for p in points {
            var n = hit(p)
            var depth = 0
            while let x = n, depth < 4 {
                if role(x) == "AXMenu" { return x }
                n = parent(x)
                depth += 1
            }
        }
        return nil
    }

    /// The highlighted item of the first open menu that has one: an
    /// AXMenuItem marked selected. Nil when no menu is open or none is
    /// highlighted yet (the report then names the app's focused element).
    static func menuSelection<N>(_ menus: [N], items: (N) -> [N], role: (N) -> String, selected: (N) -> Bool) -> N? {
        for m in menus {
            if let item = items(m).first(where: { role($0) == "AXMenuItem" && selected($0) }) { return item }
        }
        return nil
    }

    /// Each AX read here answers within 0.1 s: these run on the input queue,
    /// and an app that hangs must not hold it (and Stop) for seconds.
    static func timed(_ n: AXNode?) -> AXNode? {
        if let n { AXUIElementSetMessagingTimeout(n.element, 0.1) }
        return n
    }

    /// The nearest sheet, dialog, menu, popover or window that is or holds
    /// `n` (`FocusGuard.container`), without the window fallback.
    static func walkContainer(of n: AXNode) -> AXNode? {
        FocusGuard<AXContainer>.container(of: n, parent: { timed($0.parent) }, role: { $0.role }, subrole: { $0.subrole })
    }

    /// `walkContainer`, else the element's window (a web field can sit
    /// deeper than the walk goes).
    static func container(of n: AXNode) -> AXNode? {
        walkContainer(of: n) ?? timed(n.node(kAXWindowAttribute))
    }

    /// Where key events typed for `field` would land (`FocusGuard.fieldFocus`).
    static func fieldFocus(_ field: AXNode, app: AXNode) -> FocusGuard<AXContainer>.FieldFocus {
        AXUIElementSetMessagingTimeout(app.element, 0.1)
        return FocusGuard<AXContainer>.fieldFocus(
            focused: timed(app.focused), field: field, container: { walkContainer(of: $0) },
            window: { timed($0.node(kAXWindowAttribute)) }, role: { $0.role }, subrole: { $0.subrole },
            same: { CFEqual($0.element, $1.element) })
    }

    /// The app's on-screen window rectangles in frame pixels (the same
    /// rectangles the capture mask keeps), so the brain can check that a
    /// frame shows nothing outside them.
    public static func windowRects(of a: NSRunningApplication?, mapping: Mapping?) -> [[Int]] {
        guard let a, let m = mapping else { return [] }
        return CaptureSource.maskRects(windows: ScreenCapturer.windowBounds(pid: a.processIdentifier), mapping: m)
    }

    /// Every visible window that can put something in front of the app
    /// with `pid` (CaptureSource.coverWindows), Quartz global points.
    static func coverBounds(pid: pid_t) -> [(x: Double, y: Double, w: Double, h: Double)] {
        guard let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return []
        }
        var bundles: [pid_t: String?] = [:]
        let listed: [CaptureSource.ListedWindow] = info.compactMap { w in
            guard let owner = w[kCGWindowOwnerPID as String] as? pid_t, let layer = w[kCGWindowLayer as String] as? Int,
                  let b = w[kCGWindowBounds as String] as? [String: CGFloat] else { return nil }
            if bundles[owner] == nil { bundles[owner] = .some(NSRunningApplication(processIdentifier: owner)?.bundleIdentifier) }
            let alpha = (w[kCGWindowAlpha as String] as? Double) ?? 1
            return CaptureSource.ListedWindow(pid: owner, layer: layer, alpha: alpha, bundleID: bundles[owner] ?? nil,
                                              bounds: (Double(b["X"] ?? 0), Double(b["Y"] ?? 0), Double(b["Width"] ?? 0), Double(b["Height"] ?? 0)))
        }
        return CaptureSource.coverWindows(listed, pid: pid, own: ProcessInfo.processInfo.processIdentifier)
    }

    /// Rectangles, in frame pixels, of every window that can put something
    /// in front of the app: its windows on every layer, alerts and system
    /// prompts (not the menu bar, the clock, the Dock or notifications).
    public static func coverRects(of a: NSRunningApplication?, mapping: Mapping?) -> [[Int]] {
        guard let a, let m = mapping else { return [] }
        return CaptureSource.maskRects(windows: coverBounds(pid: a.processIdentifier), mapping: m)
    }
}

extension String {
    var nilIfEmpty: String? { isEmpty ? nil : self }
}

/// Plays the live agent's voice (PCM16 24 kHz mono chunks) as it streams in.
public final class VoicePlayer {
    let engine = AVAudioEngine()
    let node = AVAudioPlayerNode()
    let format = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 24_000, channels: 1, interleaved: false)!
    /// Setup, scheduling and flushing never overlap: a node is attached before
    /// it is connected, and scheduling on it in between crashes.
    private let lock = NSLock()
    public var onLevel: ((Double) -> Void)?

    public init() {}

    public func play(_ pcm: Data) {
        let n = pcm.count / 2
        guard n > 0, let buf = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(n)) else { return }
        buf.frameLength = AVAudioFrameCount(n)
        var samples = [Int16](repeating: 0, count: n)
        _ = samples.withUnsafeMutableBytes { pcm.copyBytes(to: $0) }
        let dst = buf.floatChannelData![0]
        for i in 0..<n { dst[i] = Float(Int16(littleEndian: samples[i])) / 32768 }
        onLevel?(AudioLevel.level(samples))
        lock.lock()
        defer { lock.unlock() }
        if node.engine == nil {
            engine.attach(node)
            engine.connect(node, to: engine.mainMixerNode, format: format)
        }
        // Core Audio can stop the engine after a hardware format change
        // while leaving its nodes attached and connected.
        if !engine.isRunning {
            node.stop()
            do { try engine.start() } catch { return }
        }
        node.scheduleBuffer(buf)
        if !node.isPlaying { node.play() }
    }

    /// Barge-in: drop whatever is still queued.
    public func flush() {
        lock.lock()
        defer { lock.unlock() }
        if node.engine != nil { node.stop() }
    }

    public func stop() {
        lock.lock()
        defer { lock.unlock() }
        if node.engine != nil { node.stop() }
        engine.stop()
    }
}
