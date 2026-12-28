import ApplicationServices
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Background clicks into Chromium browsers and Electron apps (public #2526,
/// #2137, #1297): their pages ignore mouse events posted to the process, so a
/// click goes through Accessibility once the app was asked for its tree, or
/// is refused. Only stubs and a recording poster: no app is opened or read.
@Suite struct BackgroundWebClickTests {
    /// A display far off any real screen, so no real window is under a point.
    static let mapping = Mapping(shotW: 100, shotH: 100,
                                 display: DisplayGeometry(id: 1, x: -90_000, y: -90_000, widthPt: 100, heightPt: 100, scale: 1))

    final class Calls {
        var exposed: [pid_t] = []
        var hitTests = 0
        var webFlags: [Bool] = []
    }

    func executor(web: Bool, calls: Calls, answerAfter: Int? = nil, inPage: Bool = true) -> (Executor, RecordingPoster) {
        let poster = RecordingPoster()
        let ex = Executor(mode: .background, poster: poster)
        ex.resolveOpen = { _ in .app(path: "/tmp/FixtureApp.app") }
        ex.performOpen = { _, _ in nil }
        ex.runningPID = { _ in 42 }
        ex.typesIntoSecureField = { false }
        _ = ex.execute(.open(target: "FixtureApp"), mapping: nil)  // clicks off any display go to the stub pid
        ex.webContentApp = { _ in web }
        ex.exposeWebTree = { calls.exposed.append($0) }
        ex.onNativeUI = { pid, _ in
            #expect(pid == 42)
            return !inPage
        }
        ex.axClickAt = { pid, p, isWeb, planned in
            calls.hitTests += 1
            calls.webFlags.append(isWeb)
            // The page's tree is ready after `answerAfter` hit tests.
            guard let n = answerAfter, calls.hitTests > n else { return nil }
            #expect(calls.exposed == [pid])  // asked for its tree before the hit test answered
            return ExecOutcome(ok: true, via: "ax-press", postedAt: 0, planned: planned, cursor: p)
        }
        ex.webTreeWait = 0.5
        return (ex, poster)
    }

    @Test func aLinkInAChromePageIsPressedThroughAccessibility() {
        let calls = Calls()
        let (ex, poster) = executor(web: true, calls: calls, answerAfter: 0)
        let out = ex.execute(.click(x: 50, y: 50, button: .left, count: 1), mapping: Self.mapping)
        #expect(out.ok && out.via == "ax-press")
        #expect(calls.exposed == [42] && calls.hitTests == 1 && calls.webFlags == [true])
        #expect(poster.log.isEmpty && ex.postedCount == 0)
    }

    /// The tree Chrome builds once asked comes a little later: the click looks
    /// again instead of falling back to events Chrome drops.
    @Test func aTreeBuiltLateIsWaitedFor() {
        let calls = Calls()
        let (ex, poster) = executor(web: true, calls: calls, answerAfter: 2)
        // The 3rd look answers: 5 s is a hang guard (the wait ends there), not 0.5 s
        // of wall time for two 50 ms sleeps that a busy runner can overrun.
        ex.webTreeWait = 5
        let out = ex.execute(.click(x: 50, y: 50, button: .left, count: 1), mapping: Self.mapping)
        #expect(out.ok && out.via == "ax-press")
        #expect(calls.hitTests == 3)
        #expect(poster.log.isEmpty)
    }

    /// Nothing to press there: refused, never "Clicked" through events the
    /// page drops.
    @Test func aChromeClickWithNothingToPressIsRefusedNotReportedDone() {
        let calls = Calls()
        let (ex, poster) = executor(web: true, calls: calls)
        ex.webTreeWait = 0.12
        let out = ex.execute(.click(x: 50, y: 50, button: .left, count: 1), mapping: Self.mapping)
        #expect(!out.ok && out.error == Executor.webClickRefused && out.via == "none")
        #expect(out.error?.hasPrefix("background_web_click:") == true)
        #expect(calls.hitTests >= 2)  // looked again before refusing
        #expect(poster.log.isEmpty && ex.postedCount == 0 && ex.held.isEmpty)
    }

    /// Right, double clicks and drags have no AX path: refused in such apps.
    @Test func otherMouseCommandsIntoAPageAreRefused() {
        for cmd in [Command.click(x: 50, y: 50, button: .right, count: 1), .double(x: 50, y: 50),
                    .drag(x1: 10, y1: 10, x2: 60, y2: 60)] {
            let calls = Calls()
            let (ex, poster) = executor(web: true, calls: calls)
            let out = ex.execute(cmd, mapping: Self.mapping)
            #expect(!out.ok && out.error == Executor.webClickRefused, "\(cmd)")
            #expect(poster.log.isEmpty && ex.held.isEmpty, "\(cmd)")
        }
    }

    /// A point is native app UI only when its ancestry reaches the window or
    /// the application with no page on the way. An empty hit test (a tree
    /// still being built, a busy tab past the AX timeout), a walk cut short
    /// (a page deeper than the limit, a parent that could not be read) or a
    /// page fails closed.
    @Test func onlyAProvenNativeAncestryKeepsTheEvents() {
        #expect(Executor.provenNative(["AXButton", "AXToolbar", "AXWindow"]))
        #expect(Executor.provenNative(["AXMenuBarItem", "AXMenuBar", "AXApplication"]))
        #expect(!Executor.provenNative(nil))  // the hit test found nothing
        #expect(!Executor.provenNative([]))
        #expect(!Executor.provenNative(["AXStaticText", "AXGroup", "AXWebArea", "AXScrollArea", "AXGroup", "AXWindow"]))
        let deep = Array(repeating: "AXGroup", count: Executor.nativeWalkLimit)  // cut short before the window
        #expect(!Executor.provenNative(deep))
        #expect(!Executor.provenNative(["AXGroup", "AXGroup"]))  // a parent that could not be read
        // A tree not built yet: the hit is the window itself, or a group in it.
        #expect(!Executor.provenNative(["AXWindow"], pageTreeBuilt: false))
        #expect(!Executor.provenNative(["AXGroup", "AXWindow"], pageTreeBuilt: false))
        // The accept edge: the window as the last role the walk may read.
        let edge = Array(repeating: "AXGroup", count: Executor.nativeWalkLimit - 1) + ["AXWindow"]
        #expect(Executor.provenNative(edge))
    }

    /// End to end: a point that cannot be placed is refused, nothing posted.
    @Test func aPointThatCannotBePlacedIsRefused() {
        for cmd in [Command.click(x: 50, y: 50, button: .left, count: 1), .double(x: 50, y: 50)] {
            let calls = Calls()
            let (ex, poster) = executor(web: true, calls: calls)  // onNativeUI false: not shown native
            ex.webTreeWait = 0
            let out = ex.execute(cmd, mapping: Self.mapping)
            #expect(!out.ok && out.error == Executor.webClickRefused, "\(cmd)")
            #expect(poster.log.isEmpty, "\(cmd)")
        }
    }

    /// The browser's own controls (tab strip, toolbar) are not a page: when
    /// Accessibility has nothing there, the events go to the process as before.
    @Test func aClickOutsideThePageKeepsTheEvents() {
        for cmd in [Command.click(x: 50, y: 50, button: .left, count: 1), .click(x: 50, y: 50, button: .right, count: 1)] {
            let calls = Calls()
            let (ex, poster) = executor(web: true, calls: calls, inPage: false)
            ex.webTreeWait = 0
            let out = ex.execute(cmd, mapping: Self.mapping)
            #expect(out.ok && out.via == "pid-events", "\(cmd)")
            #expect(calls.exposed == [42] && poster.log.contains { $0.0.kind == .mouseDown && $0.1 == .process(42) }, "\(cmd)")
        }
    }

    /// Keys still go to the browser's process; only mouse presses are refused.
    @Test func keysToABrowserAreUnchanged() {
        let calls = Calls()
        let (ex, poster) = executor(web: true, calls: calls)
        ex.preferAX = false
        let out = ex.execute(.press(keys: ["return"]), mapping: nil)
        #expect(out.ok && out.via == "pid-events" && !poster.log.isEmpty)
        #expect(calls.exposed.isEmpty && calls.hitTests == 0)
    }

    /// Native apps: unchanged, events to the process when AX has nothing.
    @Test func aNativeAppStillGetsPidEvents() {
        let calls = Calls()
        let (ex, poster) = executor(web: false, calls: calls)
        let out = ex.execute(.click(x: 50, y: 50, button: .left, count: 1), mapping: Self.mapping)
        #expect(out.ok && out.via == "pid-events")
        #expect(calls.exposed.isEmpty && calls.hitTests == 1 && calls.webFlags == [false])
        #expect(poster.log.allSatisfy { $0.1 == .process(42) } && !poster.log.isEmpty)
    }

    /// The live check: every Chromium browser the capture asks for its tree is
    /// a web-content app here too.
    @Test func chromiumBrowsersAreWebContentApps() {
        for id in ["com.google.Chrome", "com.microsoft.edgemac", "com.brave.Browser", "company.thebrowser.Browser"] {
            #expect(SecureFieldMask.wantsManualAccessibility(bundleID: id, electron: false))
        }
        #expect(!SecureFieldMask.wantsManualAccessibility(bundleID: "com.apple.Safari", electron: false))
        #expect(SecureFieldMask.wantsManualAccessibility(bundleID: "com.example.tool", electron: true))
    }
}
