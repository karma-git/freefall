import CoreGraphics
import Testing

@testable import FreefallClient

/// While Freefall acts, the user sees it and can stop it, in every mode, with
/// the companion on or off. Quartz points, y down.
@Suite(.serialized) struct ActivityIndicatorTests {
    /// 1440 x 900 main screen: 25 pt menu bar, 70 pt Dock at the bottom.
    static let visible = CGRect(x: 0, y: 25, width: 1440, height: 805)
    static let size = CGSize(width: 200, height: 28)

    @Test func everyTaskStateShowsAnIndicatorWithTheCompanionOnOrOff() {
        for s in [BuddyState.thinking, .working, .waiting, .paused] {
            #expect(ActivityIndicator.acting(s))
            #expect(ActivityIndicator.kind(state: s, companionOn: true) == .pill)
            #expect(ActivityIndicator.kind(state: s, companionOn: false) == .capsule)
        }
        // The done mark and an error end the task in the same place.
        #expect(ActivityIndicator.kind(state: .done, companionOn: false) == .capsule)
        #expect(ActivityIndicator.kind(state: .error, companionOn: false) == .capsule)
        #expect(ActivityIndicator.kind(state: .idle, companionOn: false) == .none)
        // A confirmation always shows, also with the companion off (it used
        // to be hidden with the buddy and could only time out).
        #expect(ActivityIndicator.kind(state: .idle, companionOn: false, confirmPending: true) == .capsule)
    }

    @Test func seenMeansOrderedInOpaqueUncoveredAndDrawn() {
        let on = ActivityIndicator.Seen(orderedIn: true, alpha: 1, occlusionVisible: true, drawn: true)
        #expect(ActivityIndicator.seen(on))
        var s = on; s.orderedIn = false; #expect(!ActivityIndicator.seen(s))
        s = on; s.alpha = 0.2; #expect(!ActivityIndicator.seen(s))
        s = on; s.occlusionVisible = false; #expect(!ActivityIndicator.seen(s))
        s = on; s.drawn = false; #expect(!ActivityIndicator.seen(s))
    }

    @Test func capsuleSitsOutsideTheFrontWindow() {
        let window = CGRect(x: 300, y: 100, width: 800, height: 500)
        let o = ActivityIndicator.capsuleOrigin(size: Self.size, frontWindow: window, visible: Self.visible)
        let r = CGRect(origin: o, size: Self.size)
        #expect(!r.intersects(window))
        #expect(Self.visible.contains(r))
        #expect(o == CGPoint(x: 300, y: 608))  // just below the window's bottom-left
    }

    @Test func capsuleNeverTakesTheTopRight() {
        // A window filling the visible frame (or a full-screen app): no room
        // outside it, so the capsule goes to the bottom-left corner.
        for window in [Self.visible, CGRect(x: 0, y: 0, width: 1440, height: 900)] {
            let o = ActivityIndicator.capsuleOrigin(size: Self.size, frontWindow: window, visible: Self.visible)
            #expect(o == CGPoint(x: 8, y: Self.visible.maxY - 8 - Self.size.height))
        }
        let o = ActivityIndicator.capsuleOrigin(size: Self.size, frontWindow: nil, visible: Self.visible)
        #expect(o.x < Self.visible.midX && o.y > Self.visible.midY)
    }

    @Test func capsuleOnlyTakesClicksOnItsStopButton() {
        let capsule = CGRect(x: 300, y: 608, width: 200, height: 28)
        let stop = CGRect(x: 440, y: 610, width: 56, height: 24)
        let pill = CGRect(x: 700, y: 400, width: 220, height: 28)
        let off = OverlayController.clickRect(companionOn: false, confirmPending: false, yields: false,
                                              pill: nil, capsule: capsule, stop: stop)
        #expect(off == stop.insetBy(dx: -2, dy: -2))
        #expect(!(off?.contains(CGPoint(x: 310, y: 620)) ?? true))  // the label part lets agent clicks through
        // A confirmation takes its whole capsule; the companion pill as before.
        #expect(OverlayController.clickRect(companionOn: false, confirmPending: true, yields: true,
                                            pill: nil, capsule: capsule, stop: stop) == capsule.insetBy(dx: -2, dy: -2))
        #expect(OverlayController.clickRect(companionOn: true, confirmPending: false, yields: false,
                                            pill: pill, capsule: nil, stop: stop) == pill.insetBy(dx: -2, dy: -2))
        #expect(OverlayController.clickRect(companionOn: false, confirmPending: false, yields: true,
                                            pill: nil, capsule: capsule, stop: stop) == nil)
    }

    @Test func watchCountsWhatTheBrainGotWithNothingOnScreen() {
        IndicatorWatch.reset()
        defer { IndicatorWatch.reset() }
        IndicatorWatch.check(.frame, at: 1)  // no task: not counted
        IndicatorWatch.publish(acting: true, shown: false, at: 10)
        IndicatorWatch.check(.frame, at: 10.1)  // inside the grace for a new task
        IndicatorWatch.publish(acting: true, shown: true, at: 10.2)
        IndicatorWatch.check(.command, at: 10.3)
        IndicatorWatch.publish(acting: true, shown: false, at: 11)  // hidden mid-task
        IndicatorWatch.check(.frame, at: 11)
        IndicatorWatch.check(.command, at: 11)
        #expect(IndicatorWatch.counts == .init(frames: 2, frameMisses: 1, commands: 2, commandMisses: 1))
        IndicatorWatch.publish(acting: false, shown: false, at: 12)
        IndicatorWatch.check(.frame, at: 12)
        #expect(IndicatorWatch.counts.misses == 2)
    }

    @Test func stopHasAWordAndA24PointTarget() {
        #expect(LabelPill.stopHit == 24)
    }
}
