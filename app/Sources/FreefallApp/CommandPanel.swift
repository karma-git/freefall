import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

/// The floating command box's content: the box on the panel's surface.
struct CommandPanelRoot: View {
    var box: PopoverView
    var body: some View { box.background(P.surface) }
}

/// The floating command box's window: a non-activating panel, as Spotlight
/// uses. It becomes the key window without making Freefall the active app,
/// so the app the user was in stays in front. With VS Code in front, the box
/// used to activate Freefall, VS Code took the front back within 0.4 s, the
/// box never got the keyboard and the typed request went into VS Code.
/// `.nonactivatingPanel` is set at creation: AppKit does not apply it fully
/// when added to the style mask later.
final class CommandBoxPanel: NSPanel {
    static func make(size: CGSize) -> CommandBoxPanel {
        let p = CommandBoxPanel(contentRect: CGRect(origin: .zero, size: size),
                                styleMask: [.titled, .closable, .fullSizeContentView, .nonactivatingPanel],
                                backing: .buffered, defer: false)
        p.becomesKeyOnlyIfNeeded = false
        return p
    }

    override var canBecomeKey: Bool { true }

    /// Input Freefall posted itself never reaches the box: the agent cannot
    /// type into it, press its gear or switch the mode (a Drive run clicked
    /// the box twice and switched to Dry-run). A user's input goes through.
    override func sendEvent(_ event: NSEvent) {
        if Self.drops(event) { return }
        super.sendEvent(event)
    }

    static func drops(_ event: NSEvent) -> Bool { InjectedInput.dropsAtOwnWindow(event.type, event.cgEvent) }
}

/// Keeps the floating command box inside the visible frame of the screen it
/// is on (public #2672). The box's height limit came from the display it
/// opened on, and a didResize observer clamped the window synchronously.
/// Moved to a shorter display with a long task, the clamp set a height below
/// the content's preferred size inside AppKit's display cycle; SwiftUI asked
/// for another constraints pass each time and AppKit aborted (SIGABRT in
/// NSDisplayCycle). Now:
/// - the height limit follows the panel's current screen, so the content
///   itself shrinks to fit;
/// - the window is only ever moved, never resized against its content;
/// - each check runs on the next main-queue turn, outside the display cycle,
///   and several notifications in one turn make one check.
/// Main thread only, like the AppDelegate that owns it.
final class CommandPanelFit {
    let panel: NSPanel
    let host: NSHostingController<CommandPanelRoot>
    private let makeBox: (CGFloat) -> PopoverView
    private let visibleFrame: (NSWindow) -> CGRect
    /// The left mouse button is down: the user may be dragging the panel.
    var dragging: () -> Bool = { NSEvent.pressedMouseButtons & 1 != 0 }
    private(set) var limit: CGFloat
    private var pending = false
    private var watch: [NSObjectProtocol] = []
    /// Checks run so far; tests use it to see that resizes settle.
    private(set) var passes = 0

    /// `visibleFrame` gives the visible frame of the screen the panel is on
    /// now; `initial` is the one it opens on.
    init(initial: CGRect, visibleFrame: @escaping (NSWindow) -> CGRect, makeBox: @escaping (CGFloat) -> PopoverView) {
        self.makeBox = makeBox
        self.visibleFrame = visibleFrame
        limit = CommandBox.maxHeight(visibleFrame: initial)
        let host = NSHostingController(rootView: CommandPanelRoot(box: makeBox(limit)))
        host.sizingOptions = [.preferredContentSize]
        host.view.setFrameSize(host.preferredContentSize)  // placed from its real size, as the popover
        self.host = host
        let p = CommandBoxPanel.make(size: host.view.frame.size)
        p.contentViewController = host
        p.setContentSize(host.view.frame.size)
        p.title = "Freefall"
        p.titleVisibility = .hidden
        p.titlebarAppearsTransparent = true
        p.level = .floating
        p.hidesOnDeactivate = false
        p.isReleasedWhenClosed = false
        p.collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary]
        p.setAccessibilityLabel("Freefall command box")
        p.setFrameOrigin(CommandBox.floatingOrigin(size: p.frame.size, visibleFrame: initial))
        panel = p
        let check: @Sendable (Notification) -> Void = { [weak self] _ in
            MainActor.assumeIsolated { self?.scheduleFit() }
        }
        watch = [NSWindow.didResizeNotification, NSWindow.didChangeScreenNotification].map {
            NotificationCenter.default.addObserver(forName: $0, object: p, queue: .main, using: check)
        }
        // A display's visible frame can change with the panel on it (another
        // resolution, the Dock shown): no resize or screen change comes then.
        watch.append(NotificationCenter.default.addObserver(
            forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main, using: check))
    }

    deinit { watch.forEach(NotificationCenter.default.removeObserver) }

    func stop() {
        watch.forEach(NotificationCenter.default.removeObserver)
        watch = []
    }

    func scheduleFit(after delay: TimeInterval = 0) {
        guard !pending else { return }
        pending = true
        DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
            MainActor.assumeIsolated { self?.fit() }
        }
    }

    /// One check: give the content the height limit of the panel's screen,
    /// then move the window inside that screen. While the mouse button is
    /// down the user may be dragging it across displays: the move waits for
    /// the release, so the panel does not jump under the pointer.
    func fit() {
        pending = false
        passes += 1
        let v = visibleFrame(panel)
        let want = CommandBox.maxHeight(visibleFrame: v)
        if want != limit {
            limit = want
            host.rootView = CommandPanelRoot(box: makeBox(want))
        }
        if dragging() {
            scheduleFit(after: 0.1)
            return
        }
        let f = panel.frame
        let o = Self.origin(of: f, in: v)
        if o != f.origin { panel.setFrameOrigin(o) }
    }

    /// Where the window goes: moved the least to lie inside `v`, never
    /// resized. One still taller than `v` (its content has not shrunk to the
    /// new limit yet, or cannot) keeps its top edge, with the ask field, at
    /// the top of `v`.
    static func origin(of f: CGRect, in v: CGRect) -> CGPoint {
        let inside = CommandBox.clamped(f, to: v)
        return f.height <= v.height ? inside.origin : CGPoint(x: inside.minX, y: v.maxY - f.height)
    }
}
