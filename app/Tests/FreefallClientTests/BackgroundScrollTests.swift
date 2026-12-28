import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Background scroll (public #2673): a scroll wheel event posted to the app's
/// process moves nothing, so the scroll bar of the scroll area under the
/// point is set through Accessibility, with the posted event as the fallback.
/// Only stubs and a recording poster: no app is opened or read.
@Suite struct BackgroundScrollTests {
    /// 1 screenshot pixel = 2 points, on a display far off any real screen.
    static let mapping = Mapping(shotW: 100, shotH: 100,
                                 display: DisplayGeometry(id: 1, x: -90_000, y: -90_000, widthPt: 200, heightPt: 200, scale: 1))

    final class Bar {
        var value: Double
        var ignoresWrites = false
        var writes: [Double] = []
        init(_ value: Double) { self.value = value }
        func scroller(hidden: Double) -> Executor.AXScroller {
            Executor.AXScroller(hidden: hidden, readValue: { self.value }, setValue: { v in
                self.writes.append(v)
                if !self.ignoresWrites { self.value = v }
                return true
            })
        }
    }

    func executor(_ scrollers: Executor.Scrollers) -> (Executor, RecordingPoster) {
        let poster = RecordingPoster()
        let ex = Executor(mode: .background, poster: poster)
        ex.resolveOpen = { _ in .app(path: "/tmp/FixtureApp.app") }
        ex.performOpen = { _, _ in nil }
        ex.runningPID = { _ in 42 }
        ex.typesIntoSecureField = { false }
        _ = ex.execute(.open(target: "FixtureApp"), mapping: nil)  // points off any display go to the stub pid
        ex.scrollersAt = { pid, _ in
            #expect(pid == 42)
            return scrollers
        }
        return (ex, poster)
    }

    @Test func theValueMovesByTheDistanceOverWhatIsHidden() {
        #expect(Executor.scrolledValue(0, by: 500, hidden: 2000) == 0.25)
        #expect(Executor.scrolledValue(0.5, by: -500, hidden: 2000) == 0.25)
        #expect(Executor.scrolledValue(0.9, by: 1000, hidden: 2000) == 1)  // clamped at the end
        #expect(Executor.scrolledValue(0.1, by: -1000, hidden: 2000) == 0)  // and at the top
        #expect(Executor.scrolledValue(0.3, by: 100, hidden: 0) == 0.3)  // nothing hidden
    }

    @Test func aScrollDownSetsTheScrollBarAndPostsNothing() {
        let bar = Bar(0)
        let (ex, poster) = executor(.init(vertical: bar.scroller(hidden: 4000)))
        // 400 screenshot pixels = 800 points down; 800 / 4000 = 0.2.
        let out = ex.execute(.scroll(x: 50, y: 50, dx: 0, dy: 400), mapping: Self.mapping)
        #expect(out.ok && out.via == "ax-scroll")
        #expect(abs(bar.value - 0.2) < 1e-9 && out.observed["vertical"] == "0.200")
        #expect(poster.log.isEmpty && ex.postedCount == 0)
    }

    @Test func aScrollUpAndAHorizontalScrollUseTheirOwnBars() {
        let v = Bar(0.5), h = Bar(0)
        let (ex, poster) = executor(.init(vertical: v.scroller(hidden: 1000), horizontal: h.scroller(hidden: 500)))
        let out = ex.execute(.scroll(x: 50, y: 50, dx: 50, dy: -100), mapping: Self.mapping)
        #expect(out.ok && out.via == "ax-scroll")
        #expect(abs(v.value - 0.3) < 1e-9 && abs(h.value - 0.2) < 1e-9)
        #expect(poster.log.isEmpty)
    }

    /// Already at the bottom: done, and nothing is written or posted.
    @Test func aScrollPastTheEndIsDoneWithoutWriting() {
        let bar = Bar(1)
        let (ex, poster) = executor(.init(vertical: bar.scroller(hidden: 1000)))
        let out = ex.execute(.scroll(x: 50, y: 50, dx: 0, dy: 200), mapping: Self.mapping)
        #expect(out.ok && out.via == "ax-scroll" && out.observed["vertical"] == "at_end")
        #expect(bar.writes.isEmpty && poster.log.isEmpty)
    }

    /// No scroll bar there (a Chromium page), or one that ignores the value:
    /// the scroll goes to the process as before.
    @Test func withoutAWorkingScrollBarTheEventIsPosted() {
        let ignoring = Bar(0)
        ignoring.ignoresWrites = true
        for scrollers in [Executor.Scrollers(), .init(vertical: ignoring.scroller(hidden: 1000)),
                          .init(horizontal: Bar(0).scroller(hidden: 1000))] {
            let (ex, poster) = executor(scrollers)
            let out = ex.execute(.scroll(x: 50, y: 50, dx: 0, dy: 200), mapping: Self.mapping)
            #expect(out.ok && out.via == "pid-events")
            #expect(poster.log.contains { $0.0.kind == .scroll && $0.1 == .process(42) })
        }
    }

    /// WebKit shows the new value a little later: read again, not posted.
    @Test func aValueShownLateStillCounts() {
        var reads = 0, target = 0.0
        let late = Executor.AXScroller(hidden: 1000, readValue: {
            reads += 1
            return reads >= 4 ? target : 0  // the first reads still show the old value
        }, setValue: { target = $0; return true })
        let (ex, poster) = executor(.init(vertical: late))
        let out = ex.execute(.scroll(x: 50, y: 50, dx: 0, dy: 100), mapping: Self.mapping)
        #expect(out.ok && out.via == "ax-scroll" && out.observed["vertical"] == "0.200")
        #expect(poster.log.isEmpty)
    }

    /// One axis moved and the other failed: reported, and nothing is posted,
    /// so the axis that moved does not move twice.
    @Test func aSecondAxisThatFailsIsReportedNotPosted() {
        let v = Bar(0), h = Bar(0)
        h.ignoresWrites = true
        let (ex, poster) = executor(.init(vertical: v.scroller(hidden: 1000), horizontal: h.scroller(hidden: 1000)))
        ex.scrollSettle = 0.02
        let out = ex.execute(.scroll(x: 50, y: 50, dx: 50, dy: 50), mapping: Self.mapping)
        #expect(out.ok && out.via == "ax-scroll")
        #expect(out.observed["vertical"] == "0.100" && out.observed["horizontal"] == "failed")
        #expect(poster.log.isEmpty)
    }

    /// Drive and dry runs never use the AX scroll path.
    @Test func onlyBackgroundUsesIt() {
        for mode in [InputMode.dryRun, .drive] {
            let ex = Executor(mode: mode, poster: RecordingPoster())
            var asked = false
            ex.scrollersAt = { _, _ in asked = true; return .init() }
            _ = ex.execute(.scroll(x: 50, y: 50, dx: 0, dy: 100), mapping: Self.mapping)
            #expect(!asked, "\(mode)")
        }
    }

    /// A modifier held down (shift scrolls sideways, cmd zooms): the event
    /// keeps it, so no scroll bar is touched.
    @Test func aScrollWithAHeldKeyKeepsTheEvent() {
        let bar = Bar(0)
        let (ex, poster) = executor(.init(vertical: bar.scroller(hidden: 1000)))
        #expect(ex.execute(.hold(key: "shift"), mapping: nil).ok)
        let out = ex.execute(.scroll(x: 50, y: 50, dx: 0, dy: 200), mapping: Self.mapping)
        #expect(out.via == "pid-events" && bar.writes.isEmpty)
        #expect(poster.log.contains { $0.0.kind == .scroll })
        _ = ex.releaseAll()
    }
}
