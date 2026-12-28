import AppKit
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

/// Public #2672: the floating command box aborted in NSDisplayCycle on two
/// displays. It moved from a tall display to a shorter one with a long task;
/// its height limit stayed the first display's, and a didResize observer set
/// a smaller frame synchronously, below the content's preferred height,
/// inside AppKit's layout pass. Here the panel is laid out off screen (never
/// ordered front) with two fake visible frames: it must settle inside the
/// shorter one with its content limited to it, and stop changing.
@MainActor
@Suite(.serialized) struct CommandPanelFitTests {
    let tall = CGRect(x: 0, y: 0, width: 1920, height: 985)       // 1920x1080 with the Dock
    let short = CGRect(x: -1512, y: 100, width: 1512, height: 640)  // a shorter display to the left

    func makeState(_ suite: String) throws -> (AppState, UserDefaults) {
        _ = NSApplication.shared
        let store = try #require(UserDefaults(suiteName: suite))
        store.removePersistentDomain(forName: suite)
        let state = AppState(store: store)
        state.keyIsSaved = { _ in true }
        state.chatgptSignIn = .missing
        state.status = .connected
        state.brainSession = "s_fit"  // longTask() is this session's active task
        state.tasks = []
        return (state, store)
    }

    func longTask() -> TaskRecord {
        var task = TaskRecord(id: "1", run: TaskBook.run(session: "s_fit", task: "1"), title: "Test", state: "active",
                              started: Date(), mode: "drive")
        task.steps = (1...60).map { Step(id: String($0), line: "test", text: "Step \($0)", status: .done) }
        return task
    }

    /// The box is at its height limit: the window is the limit plus the
    /// title bar's safe-area inset (the content sits under a transparent
    /// title bar), which the reserve in CommandBox.maxHeight leaves room for.
    func atLimit(_ p: NSPanel, _ limit: CGFloat) -> Bool {
        p.frame.height >= limit && p.frame.height <= limit + CommandBox.reserve
    }

    /// Runs layout and main-queue turns until `done` holds and the frame has
    /// not changed for 10 turns, then for 30 more turns; returns how many
    /// checks ran in that quiet tail (0 = settled, no loop).
    func settle(_ fit: CommandPanelFit, _ what: String, until done: () -> Bool) async throws -> Int {
        var ok = false
        var last = CGRect.null, same = 0
        for _ in 0..<400 {
            fit.panel.layoutIfNeeded()
            try await Task.sleep(for: .milliseconds(5))
            same = fit.panel.frame == last ? same + 1 : 0
            last = fit.panel.frame
            if done() && same >= 10 { ok = true; break }
        }
        if !ok { Issue.record("the panel did not settle: \(what), frame \(fit.panel.frame), limit \(fit.limit)") }
        let before = fit.passes
        for _ in 0..<30 {
            fit.panel.layoutIfNeeded()
            try await Task.sleep(for: .milliseconds(5))
        }
        return fit.passes - before
    }

    @Test func aResizeAcrossTwoVisibleFramesSettlesWithNoLayoutLoop() async throws {
        let suite = "ai.freefall.command-panel-fit-tests"
        let (state, store) = try makeState(suite)
        defer { store.removePersistentDomain(forName: suite) }
        var visible = tall
        let fit = CommandPanelFit(initial: tall, visibleFrame: { _ in visible },
                                  makeBox: { PopoverView(state: state, maximumHeight: $0) })
        fit.dragging = { false }
        defer { fit.stop(); fit.panel.orderOut(nil) }
        let p = fit.panel
        #expect(fit.limit == CommandBox.maxHeight(visibleFrame: tall))
        #expect(CommandBox.fits(p.frame, in: tall))

        // A long task on the tall display: the box grows to its limit there.
        state.tasks = [longTask()]
        let quietTall = try await settle(fit, "long task, tall display") {
            atLimit(p, fit.limit) && CommandBox.fits(p.frame, in: tall)
        }
        #expect(quietTall == 0)

        // Dragged onto the shorter display: AppKit reports the screen change.
        visible = short
        p.setFrameOrigin(CGPoint(x: short.minX + 40, y: short.minY))
        NotificationCenter.default.post(name: NSWindow.didChangeScreenNotification, object: p)
        let shortLimit = CommandBox.maxHeight(visibleFrame: short)
        let quietShort = try await settle(fit, "long task, short display") {
            fit.limit == shortLimit && atLimit(p, shortLimit) && CommandBox.fits(p.frame, in: short)
        }
        #expect(quietShort == 0, "no check keeps running once the panel fits")
        #expect(fit.limit == shortLimit)
        #expect(CommandBox.fits(p.frame, in: short))

        // Short and long task updates on the same panel, on the short display.
        var shortHeight: CGFloat = 0
        for round in 0..<3 {
            state.tasks = []
            let q1 = try await settle(fit, "idle, round \(round)") {
                p.frame.height < shortLimit - 50 && CommandBox.fits(p.frame, in: short)
            }
            #expect(q1 == 0)
            if round == 0 { shortHeight = p.frame.height } else { #expect(p.frame.height == shortHeight) }
            state.tasks = [longTask()]
            let q2 = try await settle(fit, "long task, round \(round)") {
                atLimit(p, shortLimit) && CommandBox.fits(p.frame, in: short)
            }
            #expect(q2 == 0)
        }
        #expect(fit.passes < 40, "one check per change, not a loop: \(fit.passes)")
    }

    /// Several resize notifications in one main-queue turn make one check,
    /// and no check runs inside the notification itself.
    @Test func resizeNotificationsAreCoalescedAndDeferred() async throws {
        let suite = "ai.freefall.command-panel-fit-tests-2"
        let (state, store) = try makeState(suite)
        defer { store.removePersistentDomain(forName: suite) }
        let fit = CommandPanelFit(initial: tall, visibleFrame: { _ in self.tall },
                                  makeBox: { PopoverView(state: state, maximumHeight: $0) })
        fit.dragging = { false }
        defer { fit.stop() }
        let start = fit.passes
        for _ in 0..<5 {
            NotificationCenter.default.post(name: NSWindow.didResizeNotification, object: fit.panel)
        }
        #expect(fit.passes == start, "never inside AppKit's resize")
        try await Task.sleep(for: .milliseconds(50))  // the main queue runs the deferred check
        #expect((start + 1...start + 2).contains(fit.passes), "one check, maybe one more for a layout resize")
    }

    /// The window is moved, never resized; one taller than the visible frame
    /// keeps its top edge (the ask field) on screen.
    @Test func theOriginKeepsTheTopEdgeOnScreen() {
        let v = short
        // Fits: moved the least to lie inside.
        let below = CGRect(x: v.minX - 30, y: v.minY - 50, width: 360, height: 400)
        let o = CommandPanelFit.origin(of: below, in: v)
        #expect(CommandBox.fits(CGRect(origin: o, size: below.size), in: v))
        #expect(o == CGPoint(x: v.minX, y: v.minY))
        // Taller than the screen: the top sits at the top, x is clamped.
        let tallFrame = CGRect(x: v.maxX - 100, y: v.minY - 300, width: 360, height: v.height + 200)
        let t = CommandPanelFit.origin(of: tallFrame, in: v)
        #expect(t.y + tallFrame.height == v.maxY)
        #expect(t.x == v.maxX - 360)
        // Already inside: unchanged.
        let inside = CGRect(x: v.minX + 10, y: v.minY + 10, width: 360, height: 300)
        #expect(CommandPanelFit.origin(of: inside, in: v) == inside.origin)
    }

    /// While the mouse button is down (a drag across displays) the panel is
    /// not moved; the move comes once it is released.
    @Test func noMoveWhileTheMouseButtonIsDown() async throws {
        let suite = "ai.freefall.command-panel-fit-tests-3"
        let (state, store) = try makeState(suite)
        defer { store.removePersistentDomain(forName: suite) }
        var down = true
        let fit = CommandPanelFit(initial: short, visibleFrame: { _ in self.short },
                                  makeBox: { PopoverView(state: state, maximumHeight: $0) })
        fit.dragging = { down }
        defer { fit.stop() }
        // The box gets its real height on its first layout passes, and a
        // window that grows keeps its top edge: let that settle first.
        _ = try await settle(fit, "first layout") { true }
        let straddling = CGPoint(x: short.minX - 100, y: short.minY + 20)
        fit.panel.setFrameOrigin(straddling)
        let held = fit.panel.frame
        fit.fit()
        // Not moved by the fit: the same left edge and top edge (a late
        // content resize may still change the height, never these).
        func unmoved() -> Bool { fit.panel.frame.minX == held.minX && fit.panel.frame.maxY == held.maxY }
        #expect(unmoved())
        try await Task.sleep(for: .milliseconds(250))
        #expect(unmoved(), "still held: \(fit.panel.frame) vs \(held)")
        down = false
        try await Task.sleep(for: .milliseconds(250))
        #expect(CommandBox.fits(fit.panel.frame, in: short), "moved inside once released: \(fit.panel.frame)")
    }
}
