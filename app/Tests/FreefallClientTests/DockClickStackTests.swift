import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Drive in Private mode (public #2693, macOS 26.6 and 27.2): the Dock keeps a
/// window at the Dock level (20) that covers the whole display. A real click
/// goes through it, but the click stack counted it on top of the target, so
/// every click failed with off_target_window. Only window rows, no app.
@Suite struct DockClickStackTests {
    static let dock: pid_t = 77, target: pid_t = 500, own: pid_t = 700
    static let display = CGRect(x: 0, y: 0, width: 1000, height: 800)
    static let bar = CGRect(x: 300, y: 740, width: 400, height: 60)
    static let mapping = Mapping(shotW: 1000, shotH: 800, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1000, heightPt: 800, scale: 1))

    func row(_ pid: pid_t, layer: Int, _ r: CGRect, name: String) -> [String: Any] {
        [kCGWindowOwnerPID as String: NSNumber(value: pid), kCGWindowLayer as String: NSNumber(value: layer),
         kCGWindowAlpha as String: NSNumber(value: 1.0), kCGWindowNumber as String: NSNumber(value: 0),
         kCGWindowOwnerName as String: name,
         kCGWindowBounds as String: ["X": r.minX, "Y": r.minY, "Width": r.width, "Height": r.height] as [String: CGFloat]]
    }

    var dockLevel: Int { Int(CGWindowLevelForKey(.dockWindow)) }

    /// The window list from the report: the Dock's display-sized row at layer
    /// 20 above the target's window.
    func info(dockOwner: pid_t = dock, dockRect: CGRect = display) -> [[String: Any]] {
        [row(dockOwner, layer: dockLevel, dockRect, name: "Dock"),
         row(Self.target, layer: 0, CGRect(x: 100, y: 100, width: 600, height: 500), name: "FixtureApp")]
    }

    func clicks(at p: (Int, Int), _ info: [[String: Any]], bar: [CGRect]? = [bar],
                displays: [CGRect] = [display]) -> (ok: Bool, out: ExecOutcome, posted: Bool) {
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, targetApp: "FixtureApp", poster: poster)
        ex.boundTarget = { ProcessIdentity(pid: Self.target, startSec: 1, startUsec: 0) }
        ex.frontmostPID = { Self.target }  // the target is in front: nothing is brought forward
        ex.bringForward = { _ in }
        ex.frontmostWait = 0
        ex.pointerLocation = { (5, 5) }
        ex.windowStack = {
            Executor.clickStack(info, target: Self.target, own: Self.own, ownClickThrough: [], ownTakingClicks: [],
                                pointer: (5, 5), windowServer: nil, dock: (Self.dock, displays, bar))
        }
        let out = ex.execute(.click(x: p.0, y: p.1, button: .left, count: 1), mapping: Self.mapping)
        return (out.ok, out, !poster.log.isEmpty)
    }

    @Test func theDocksDisplaySizedWindowDoesNotBlockAClickOnTheTarget() {
        let r = clicks(at: (400, 300), info())
        #expect(r.ok && r.posted && r.out.via == "hid-events")
    }

    /// The Dock's bar still blocks: a click there would press a Dock icon.
    @Test func theDockBarStillBlocks() {
        let r = clicks(at: (500, 760), info() + [row(Self.target, layer: 0, CGRect(x: 0, y: 600, width: 1000, height: 200), name: "FixtureApp")])
        #expect(!r.ok && !r.posted && r.out.error == "off_target_window: blocked by another app's window")
        #expect(r.out.localNote?.text == "Blocked by Dock")
    }

    /// The bar could not be read: the row blocks as before (fail closed).
    @Test func anUnreadableBarKeepsTheRow() {
        let r = clicks(at: (400, 300), info(), bar: nil)
        #expect(!r.ok && !r.posted && r.out.localNote?.text == "Blocked by Dock")
    }

    /// Only the real Dock's row that covers a whole display is dropped: a
    /// smaller Dock row, a Dock row covering only part of it, or another
    /// app's display-sized row at layer 20 still blocks.
    @Test func otherLayer20RowsStillBlock() {
        #expect(!clicks(at: (400, 300), info(dockOwner: 600)).ok)  // another process named "Dock"
        #expect(!clicks(at: (400, 300), info(dockRect: CGRect(x: 200, y: 200, width: 400, height: 300))).ok)
        #expect(!clicks(at: (400, 300), info(dockRect: CGRect(x: 0, y: 0, width: 1000, height: 700))).ok)
        // Not the Dock level: a full-display Dock row at another layer still blocks.
        let other = [row(Self.dock, layer: 25, Self.display, name: "Dock")] + Array(info().dropFirst())
        #expect(!clicks(at: (400, 300), other).ok)
    }

    /// Two displays: the row matches the second display's bounds.
    @Test func theRowOnASecondDisplayIsDroppedToo() {
        let second = CGRect(x: 1000, y: 0, width: 1920, height: 1080)
        let rows = [row(Self.dock, layer: dockLevel, second, name: "Dock"), row(Self.dock, layer: dockLevel, Self.display, name: "Dock"),
                    row(Self.target, layer: 0, CGRect(x: 100, y: 100, width: 600, height: 500), name: "FixtureApp")]
        #expect(clicks(at: (400, 300), rows, displays: [Self.display, second]).ok)
    }

    /// The band that blocks: the bar's edge of the display, twice the bar's
    /// depth (magnification), its whole length. Off any display (autohidden)
    /// or empty: nil, so the row blocks.
    @Test func theBandCoversTheDockEdgeAndFailsClosed() {
        let d = Self.display  // 1000 x 800
        #expect(DockProcess.band([Self.bar], displays: [d]) == [CGRect(x: 0, y: 680, width: 1000, height: 120)])
        let left = CGRect(x: 0, y: 200, width: 70, height: 400)
        #expect(DockProcess.band([left], displays: [d]) == [CGRect(x: 0, y: 0, width: 140, height: 800)])
        let right = CGRect(x: 930, y: 200, width: 70, height: 400)
        #expect(DockProcess.band([right], displays: [d]) == [CGRect(x: 860, y: 0, width: 140, height: 800)])
        // Two lists (apps, then folders and Trash) make one bar.
        let two = [CGRect(x: 300, y: 740, width: 250, height: 60), CGRect(x: 560, y: 740, width: 140, height: 60)]
        #expect(DockProcess.band(two, displays: [d]) == [CGRect(x: 0, y: 680, width: 1000, height: 120)])
        // A second display with a negative origin.
        let other = CGRect(x: -1920, y: -200, width: 1920, height: 1080)
        let there = CGRect(x: -1200, y: 810, width: 500, height: 70)
        #expect(DockProcess.band([there], displays: [d, other]) == [CGRect(x: -1920, y: 740, width: 1920, height: 140)])
        // Autohidden: the list sits past the display edge.
        #expect(DockProcess.band([CGRect(x: 300, y: 798, width: 400, height: 60)], displays: [d]) == nil)
        #expect(DockProcess.band([], displays: [d]) == nil)
    }

    /// End to end: a click just above the bar, where a magnified icon grows,
    /// is refused; one well above it passes.
    @Test func aClickWhereMagnifiedIconsGrowIsRefused() {
        let rows = info() + [row(Self.target, layer: 0, CGRect(x: 0, y: 600, width: 1000, height: 200), name: "FixtureApp")]
        let band = DockProcess.band([Self.bar], displays: [Self.display])
        #expect(!clicks(at: (500, 700), rows, bar: band).ok)
        #expect(clicks(at: (500, 640), rows, bar: band).ok)
    }

    @Test func coversAllowsAPointOfSlackOnly() {
        #expect(Executor.covers(CGRect(x: 0.5, y: 0, width: 999.5, height: 800), Self.display))
        #expect(!Executor.covers(CGRect(x: 0, y: 0, width: 990, height: 800), Self.display))
        #expect(!Executor.covers(CGRect(x: 0, y: 25, width: 1000, height: 800), Self.display))
    }
}
