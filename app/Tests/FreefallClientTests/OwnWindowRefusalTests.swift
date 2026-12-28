import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// The agent never acts on Freefall's own windows: in a Drive run with
/// Freefall in front, two clicks landed on its command box and switched the
/// app to Dry-run. A press, drag, scroll or release at a point where a
/// Freefall window is on top, or a key while Freefall is the app in front, is
/// refused with stale_target and nothing is posted. The window list and the
/// front app are stubs; events go to a RecordingPoster, never to the OS.
@Suite struct OwnWindowRefusalTests {
    func drive() -> (Executor, RecordingPoster) {
        let poster = RecordingPoster()
        let e = Executor(mode: .drive, poster: poster)
        e.frontmostPID = { 501 }
        e.ownWindowAt = { _ in false }
        e.pointerLocation = { (5, 5) }
        e.typesIntoSecureField = { false }  // not a password field (no real app is read)
        return (e, poster)
    }

    let m = Mapping(shotW: 1000, shotH: 1000, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1000, heightPt: 1000, scale: 1))

    @Test func aClickOnAFreefallWindowIsRefusedAndPostsNothing() {
        let (e, poster) = drive()
        e.ownWindowAt = { p in p.x > 250 && p.x < 550 && p.y > 200 && p.y < 320 }  // the command box
        for c in [Command.click(x: 300, y: 277, button: .left, count: 1), .click(x: 500, y: 260, button: .left, count: 1),
                  .double(x: 300, y: 277), .scroll(x: 300, y: 277, dx: 0, dy: -3), .drag(x1: 10, y1: 10, x2: 300, y2: 277)] {
            let out = e.execute(c, mapping: m)
            #expect(!out.ok && out.error == "stale_target", "\(c)")
            #expect(out.observed["detail"] == Executor.ownWindowPoint)
        }
        #expect(poster.log.isEmpty && e.postedCount == 0)
    }

    @Test func aClickBesideFreefallsWindowsGoesThrough() {
        let (e, poster) = drive()
        e.ownWindowAt = { p in p.x > 900 }
        let out = e.execute(.click(x: 100, y: 100, button: .left, count: 1), mapping: m)
        #expect(out.ok && poster.log.contains { $0.0.kind == .mouseDown })
    }

    @Test func keysWhileFreefallIsInFrontAreRefused() {
        let (e, poster) = drive()
        e.frontmostPID = { e.ownPID }
        for c in [Command.press(keys: ["cmd", "t"]), .type(text: "hello"), .hold(key: "shift")] {
            let out = e.execute(c, mapping: m)
            #expect(!out.ok && out.error == "stale_target", "\(c)")
            #expect(out.observed["detail"] == Executor.ownWindowKeys)
        }
        #expect(poster.log.isEmpty)
    }

    /// The command box is a non-activating panel: it can have the keyboard
    /// with another app in front. Keys are refused then too; a click beside
    /// it goes through (it takes the keyboard from the box by itself).
    @Test func keysWhileTheCommandBoxHasTheKeyboardAreRefused() {
        let (e, poster) = drive()
        e.commandBoxHasKeyboard = { true }
        for c in [Command.press(keys: ["cmd", "t"]), .type(text: "hello"), .hold(key: "shift")] {
            let out = e.execute(c, mapping: m)
            #expect(!out.ok && out.error == "stale_target", "\(c)")
            #expect(out.observed["detail"] == Executor.ownBoxKeys)
        }
        #expect(poster.log.isEmpty)
        #expect(e.execute(.click(x: 100, y: 100, button: .left, count: 1), mapping: m).ok)
    }

    @Test func aHoldMouseWithoutAPointUsesTheRealPointer() {
        let (e, poster) = drive()
        e.ownWindowAt = { p in p == CGPoint(x: 5, y: 5) }
        let out = e.execute(.holdMouse(button: .left), mapping: m)
        #expect(out.error == "stale_target" && poster.log.isEmpty)
    }

    /// A button or key held earlier is let go even with Freefall now on top or in front.
    @Test func releasingIsNeverRefused() {
        let (e, poster) = drive()
        #expect(e.execute(.holdMouse(button: .left), mapping: m).ok)
        #expect(e.execute(.hold(key: "shift"), mapping: m).ok)
        e.ownWindowAt = { _ in true }
        e.frontmostPID = { e.ownPID }
        let mouse = e.execute(.releaseMouse, mapping: m)
        #expect(mouse.ok && poster.log.contains { $0.0.kind == .mouseUp })
        let key = e.execute(.release(key: "shift"), mapping: m)
        #expect(key.ok && poster.log.contains { $0.0.kind == .keyUp })
    }

    // MARK: - The window list

    static func row(_ pid: pid_t, _ n: Int, _ r: CGRect, alpha: Double = 1, layer: Int32 = 0) -> [String: Any] {
        [kCGWindowOwnerPID as String: NSNumber(value: pid), kCGWindowNumber as String: NSNumber(value: n),
         kCGWindowAlpha as String: NSNumber(value: alpha), kCGWindowLayer as String: NSNumber(value: layer),
         kCGWindowBounds as String: ["X": r.minX, "Y": r.minY, "Width": r.width, "Height": r.height] as [String: CGFloat]]
    }

    @Test func theFrontmostWindowAtThePointNamesItsOwner() {
        let own: pid_t = 900
        let rows = [
            Self.row(own, 1, CGRect(x: 0, y: 0, width: 1000, height: 1000)),  // the overlay, click-through
            Self.row(own, 2, CGRect(x: 250, y: 200, width: 300, height: 120)),  // the command box
            Self.row(501, 3, CGRect(x: 0, y: 0, width: 1000, height: 800)),  // Safari
        ]
        func owner(_ x: Double, _ y: Double, takingClicks: [CGRect] = []) -> pid_t? {
            Executor.topOwner(rows, at: CGPoint(x: x, y: y), own: own, ownClickThrough: [1], ownTakingClicks: takingClicks,
                              windowServer: nil)
        }
        #expect(owner(300, 277) == own, "the command box")
        #expect(owner(100, 100) == 501, "the overlay lets the click through to Safari")
        #expect(owner(100, 900) == nil)
        #expect(owner(100, 100, takingClicks: [CGRect(x: 90, y: 90, width: 20, height: 20)]) == own, "the pill takes clicks")
        let faded = [Self.row(own, 2, CGRect(x: 0, y: 0, width: 500, height: 500), alpha: 0), Self.row(501, 3, CGRect(x: 0, y: 0, width: 500, height: 500))]
        #expect(Executor.topOwner(faded, at: CGPoint(x: 10, y: 10), own: own, ownClickThrough: [], ownTakingClicks: [],
                                  windowServer: nil) == 501)
    }
}
