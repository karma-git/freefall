import ApplicationServices
import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// real-119 ("set the theme to Dark"): the model clicked the select, saw the
/// open list and clicked "Dark" at its place; the value never changed, and
/// the follow-up clicks were refused as stale_target while the menu opened
/// and closed. A left click on an item of an open menu is now pressed
/// through Accessibility, and is not stale for the screen the menu changed.
/// Nothing reaches the OS: the hit test, the press and the poster are stubs.
@Suite struct OpenMenuPickTests {
    let m = Mapping(shotW: 1000, shotH: 1000, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1000, heightPt: 1000, scale: 1))

    @Test func onlyAnItemOfAnOpenMenuCounts() {
        #expect(Executor.openMenuItemIndex(["AXMenuItem", "AXMenu", "AXApplication"]) == 0)
        #expect(Executor.openMenuItemIndex(["AXStaticText", "AXMenuItem", "AXMenu"]) == 1, "its title")
        #expect(Executor.openMenuItemIndex(["AXImage", "AXGroup", "AXMenuItem", "AXMenu"]) == 2)
        #expect(Executor.openMenuItemIndex(["AXMenuBarItem", "AXMenuBar", "AXApplication"]) == nil, "a menu bar title")
        #expect(Executor.openMenuItemIndex(["AXMenuItem"]) == nil, "no menu around it")
        #expect(Executor.openMenuItemIndex(["AXButton", "AXGroup", "AXWebArea"]) == nil)
        #expect(Executor.openMenuItemIndex(["AXGroup", "AXGroup", "AXGroup", "AXMenuItem", "AXMenu"]) == nil, "too far up")
    }

    /// Freefall's overlay covers every screen and, while the pointer is over
    /// a pill, takes mouse events: then a system-wide hit test fails
    /// anywhere (a test Mac probe). The menu hit test asks the app instead,
    /// and never Freefall's own process.
    @Test func theMenuHitTestAsksTheAppNeverFreefall() {
        let own: pid_t = 100
        #expect(Executor.menuHitPID(target: 501, under: 777, own: own) == 501, "the shared app")
        #expect(Executor.menuHitPID(target: nil, under: 777, own: own) == 777, "the app whose window is under the point")
        #expect(Executor.menuHitPID(target: nil, under: own, own: own) == nil, "never Freefall's own windows")
        #expect(Executor.menuHitPID(target: own, under: 777, own: own) == nil)
        #expect(Executor.menuHitPID(target: nil, under: nil, own: own) == nil)
    }

    func executor(_ mode: InputMode, target: String? = nil) -> (Executor, RecordingPoster, () -> Int) {
        let poster = RecordingPoster()
        let e = Executor(mode: mode, targetApp: target, poster: poster)
        e.frontmostPID = { 501 }
        e.pointerLocation = { (5, 5) }
        var presses = 0
        e.openMenuItemAt = { _ in AXNode.application(pid: 501) }
        e.pressMenuItem = { _ in presses += 1; return true }
        return (e, poster, { presses })
    }

    @Test func aClickOnAnOpenMenuItemIsPressedAndPostsNothing() {
        let (e, poster, presses) = executor(.drive)
        let out = e.execute(.click(x: 300, y: 300, button: .left, count: 1), mapping: m)
        #expect(out.ok && out.via == "ax" && presses() == 1)
        #expect(poster.log.isEmpty)
    }

    @Test func otherClicksAndAMissingMenuGoTheUsualWay() {
        let (e, poster, presses) = executor(.drive)
        _ = e.execute(.click(x: 300, y: 300, button: .right, count: 1), mapping: m)
        _ = e.execute(.double(x: 300, y: 300), mapping: m)
        #expect(presses() == 0 && poster.log.contains { $0.0.kind == .mouseDown })
        e.openMenuItemAt = { _ in nil }
        _ = e.execute(.click(x: 300, y: 300, button: .left, count: 1), mapping: m)
        #expect(presses() == 0)
        // A failed press falls back to the click as before.
        e.openMenuItemAt = { _ in AXNode.application(pid: 501) }
        e.pressMenuItem = { _ in false }
        let before = poster.log.count
        _ = e.execute(.click(x: 300, y: 300, button: .left, count: 1), mapping: m)
        #expect(poster.log.count > before)
    }

    @Test func withAKeyHeldOrAnotherAppsMenuNothingIsPressed() {
        let (e, _, presses) = executor(.drive)
        #expect(e.execute(.hold(key: "shift"), mapping: m).ok)
        _ = e.execute(.click(x: 300, y: 300, button: .left, count: 1), mapping: m)
        #expect(presses() == 0, "shift+click is a modified pick")
        let (shared, _, sharedPresses) = executor(.background, target: "FreefallNoSuchFixtureApp")
        _ = shared.execute(.click(x: 300, y: 300, button: .left, count: 1), mapping: m)
        #expect(sharedPresses() == 0, "with a shared app, only its own menus")
    }

    /// The pump: a click planned on an older frame where the screen changed
    /// at its point is stale, unless an open menu's item is there now and
    /// that menu was already open on the frame (the last focus read before
    /// it was in the menu). Stand-in containers: app elements of pids that
    /// are never read, only compared.
    @MainActor @Test func aClickOnAMenuOpenOnItsFrameIsNotRefusedAsStale() async {
        let menu = AXContainer(AXUIElementCreateApplication(90_011))
        let window = AXContainer(AXUIElementCreateApplication(90_012))
        // The click at (300,300) of a 1000 px frame on a 1000 pt display: (300,300) global too.
        let item = MenuSnapshot.Item(title: "Dark", frame: CGRect(x: 250, y: 290, width: 200, height: 20))
        struct Case {
            var menuNow = true
            var read: AXContainer?
            var nowTitle = "Dark"
            var snapshot: [MenuSnapshot.Item]? = nil  // the open-menu read before the frame
            var table: [(rect: CGRect, title: String)]? = nil  // the frame's element table
            var stale: Bool
            var why: String
        }
        func session(_ c: Case) -> ClientSession {
            var config = SessionConfig()
            config.mode = .background
            config.targetApp = "FreefallNoSuchFixtureApp"  // never reaches an app: no_target_app after the check
            let s = ClientSession(config: config)
            s.latest = m
            if let r = c.read { s.focusGuard.record(r, at: -10.5) }
            if let items = c.snapshot { s.recordMenu(MenuSnapshot(menu: menu, items: items), at: -10.5) }
            if let t = c.table { s.frameMenuItems[7] = t }
            s.history.record(seq: 7, ts: -10, changedRect: nil)
            s.history.record(seq: 8, ts: -9, changedRect: [0, 0, 1000, 1000])  // the screen changed at the point
            s.executor.openMenuItemAt = { _ in c.menuNow ? AXNode.application(pid: 777) : nil }
            s.executor.pressMenuItem = { _ in false }
            s.menuOfItem = { _ in menu }
            s.titleOfItem = { _ in c.nowTitle }
            return s
        }
        let cases = [
            Case(read: menu, snapshot: [item], stale: false,
                 why: "the menu was open on the frame and the same item is under the point"),
            Case(read: menu, table: [(rect: CGRect(x: 250, y: 290, width: 200, height: 20), title: "Dark")], stale: false,
                 why: "the frame's element table had the same item there"),
            Case(read: menu, nowTitle: "Move to Trash", snapshot: [item], stale: true,
                 why: "another item is under the point now (the menu scrolled or was rebuilt)"),
            Case(read: menu, nowTitle: "Move to Trash", snapshot: [item],
                 table: [(rect: CGRect(x: 250, y: 290, width: 200, height: 20), title: "Move to Trash")], stale: true,
                 why: "the two records of the frame disagree"),
            Case(read: menu, stale: true, why: "nothing recorded the item there on the frame"),
            Case(read: menu, snapshot: [MenuSnapshot.Item(title: "Dark", frame: CGRect(x: 0, y: 0, width: 10, height: 10))],
                 stale: true, why: "the frame's menu read had no item at the point"),
            Case(read: window, snapshot: [item], stale: true,
                 why: "the menu opened after the frame: written blind, its items may sit elsewhere"),
            Case(read: nil, snapshot: [item], stale: true, why: "no focus read before the frame"),
            Case(menuNow: false, read: menu, snapshot: [item], stale: true, why: "no open menu at the point now"),
        ]
        for c in cases {
            let s = session(c)
            var got: ExecOutcome?
            s.events.commandDone = { _, out in got = out }
            s.queue = [WireCommand(cmdID: "c_1", line: "click 300 300", frameSeq: 7, mode: "background")]
            s.pump()
            for _ in 0..<200 where got == nil { try? await Task.sleep(nanoseconds: 10_000_000) }
            #expect(c.stale ? got?.error == "stale_target" : got?.error != "stale_target", "\(c.why)")
            #expect(s.executor.postedCount == 0)
        }
    }

    @Test func theItemCheckNeedsEveryRecordToAgree() {
        #expect(ClientSession.menuItemUnchanged(now: "Dark", atFrame: ["Dark", nil]))
        #expect(ClientSession.menuItemUnchanged(now: "Dark", atFrame: [nil, "Dark"]))
        #expect(ClientSession.menuItemUnchanged(now: "Dark", atFrame: ["Dark", "Dark"]))
        #expect(!ClientSession.menuItemUnchanged(now: "Dark", atFrame: [nil, nil]), "no record proves nothing")
        #expect(!ClientSession.menuItemUnchanged(now: "Delete", atFrame: ["Dark", nil]))
        #expect(!ClientSession.menuItemUnchanged(now: "Dark", atFrame: ["Dark", "Delete"]))
    }
}
