import AppKit
import Foundation
import SwiftUI
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// The pill's Stop and Esc twice say "Stopped" on screen. Seen on a test Mac:
/// moving the pointer onto Stop is a touch, so the task pauses first and the
/// brain already says "Paused"; its answer to the Stop is then nothing (it
/// sends a label only when it changes), and the capsule kept saying "Paused"
/// after a Stop that had worked. Offline: an overlay that is never shown.
@MainActor @Suite struct StopLabelTests {
    func session() -> ClientSession {
        var cfg = SessionConfig()
        cfg.mode = .dryRun
        cfg.inputTap = false
        cfg.captureEnabled = false
        return ClientSession(config: cfg, overlay: OverlayController())
    }

    func label(_ s: ClientSession, _ label: String) {
        s.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": .string(label)]))
    }

    @Test func stopAfterATouchPauseSaysStopped() throws {
        let s = session()
        let model = try #require(s.overlay?.model)
        label(s, "Working")
        s.userInput(.interrupt)  // the pointer moving onto Stop
        label(s, "Paused")  // the brain's answer to the touch
        #expect(model.labelText == "Paused")
        s.userStop()  // the click on Stop (start() sets model.onStop to this)
        #expect(s.stopped)
        #expect(model.state == .paused && model.labelText == "Stopped")
    }

    @Test func theBrainsPausedAfterAStopKeepsStopped() throws {
        let s = session()
        let model = try #require(s.overlay?.model)
        label(s, "Working")
        s.userStop()
        label(s, "Paused")  // the brain's answer to the nack, when it was working
        #expect(model.state == .paused && model.labelText == "Stopped")
    }

    @Test func escTwiceAndStopShowTheSameLabel() throws {
        let s = session()
        let model = try #require(s.overlay?.model)
        label(s, "Working")
        s.userInput(.killAll)
        label(s, "Paused")
        #expect(model.state == .paused && model.labelText == "Stopped")
    }

    @Test func aTouchPauseStillSaysPaused() throws {
        let s = session()
        let model = try #require(s.overlay?.model)
        label(s, "Working")
        s.userInput(.interrupt)
        label(s, "Paused")
        #expect(!s.stopped && model.labelText == "Paused")
    }

    /// Moving onto Stop pauses the task; the pill keeps its width, so Stop
    /// (at its trailing edge) does not move out from under the pointer.
    @Test func aPausedPillKeepsItsWidthUntilItActsAgain() {
        let m = BuddyModel()
        m.visible = false
        m.capsuleRect = CGRect(x: 40, y: 500, width: 212, height: 28)
        m.set(state: .working, text: "Scrolling the long document")
        #expect(m.holdWidth == nil)
        m.set(state: .paused, text: "Paused")
        #expect(m.holdWidth == 212)
        m.capsuleRect = CGRect(x: 40, y: 500, width: 212, height: 28)
        m.set(state: .paused, text: "Stopped")  // the click on Stop
        #expect(m.holdWidth == 212)
        m.set(state: .thinking, text: "Thinking")  // the next task
        #expect(m.holdWidth == nil)
        m.set(state: .idle, text: "")
        m.set(state: .paused, text: "Stopped")  // Stop from rest: nothing to hold
        #expect(m.holdWidth == nil)
    }

    @Test func theBuddysPillHoldsItsWidthToo() {
        let m = BuddyModel()
        m.visible = true
        m.pillRect = CGRect(x: 300, y: 300, width: 180, height: 28)
        m.set(state: .working, text: "Typing in Search")
        m.set(state: .paused, text: "Paused")
        #expect(m.holdWidth == 180)
    }

    /// Buddy on: the pill sits under the buddy, which follows the pointer.
    /// After the touch that pauses it, the buddy waits, so the pointer can
    /// reach Stop; it keeps waiting while the pointer is over the pill.
    @Test func aPausedBuddyWaitsForThePointerToReachStop() {
        let m = BuddyModel()
        m.visible = true
        m.pillRect = CGRect(x: 300, y: 300, width: 180, height: 28)
        m.set(state: .working, text: "Scrolling")
        #expect(m.holdUntil == nil)
        let before = BuddyModel.now
        m.set(state: .paused, text: "Paused")
        #expect((m.holdUntil ?? 0) >= before + BuddyModel.pausedHold - 0.1)
        #expect(m.holdsOverPausedPill(pointer: CGPoint(x: 460, y: 314)))  // on Stop
        #expect(!m.holdsOverPausedPill(pointer: CGPoint(x: 700, y: 600)))
        let tip = m.pose.tip
        m.advance(pointer: CGPoint(x: 460, y: 314), now: before + 10)  // the first hold is over
        #expect(m.pose.tip == tip)  // over the pill: still waiting
        #expect((m.holdUntil ?? 0) >= before + 10.4)
    }

    @Test func aBuddyAtRestStillFollows() {
        let m = BuddyModel()
        m.visible = true
        m.set(state: .idle, text: "")
        m.set(state: .paused, text: "Stopped")  // Stop from rest
        #expect(m.holdUntil == nil)
    }

    @Test func aHeldPillIsAsWideAsTheActingOne() {
        func width(_ v: LabelPill) -> CGFloat {
            let host = NSHostingView(rootView: v)
            host.layoutSubtreeIfNeeded()
            return host.fittingSize.width
        }
        let acting = width(LabelPill(state: .working, text: "Scrolling the long document", onStop: {}))
        let paused = width(LabelPill(state: .paused, text: "Paused", onStop: {}))
        let held = width(LabelPill(state: .paused, text: "Paused", minWidth: acting, onStop: {}))
        #expect(paused < acting - 20)  // what moved Stop before
        #expect(abs(held - acting) < 0.5)
    }

    @Test func theNextTaskShowsItsOwnLabels() throws {
        let s = session()
        let model = try #require(s.overlay?.model)
        s.userStop()
        s.resumeInput()  // what the app does before a new task
        label(s, "Thinking")
        #expect(model.state == .thinking)
        label(s, "Paused")
        #expect(model.labelText == "Paused")
    }
}
