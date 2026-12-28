import AppKit
import CoreGraphics
import Foundation
import Testing

@testable import FreefallClient
import FreefallCore

/// The confirmation pill never says yes on its own: Now has no Return shortcut,
/// ignores the first second, ignores input Freefall posted (tagged, or while
/// the executor acts), takes a click or key only after the user's pointer has
/// rested on the pill 0.8 s, and every approval is logged with its source. No
/// event is posted: CGEvents are built only to read their fields.
@Suite struct ConfirmPillTests {
    final class Box: @unchecked Sendable {
        var t = 100.0
        var injected: String?
        var answers: [(String, Bool)] = []
        var log: [String] = []
    }

    func model() -> (BuddyModel, Box) {
        let m = BuddyModel()
        let b = Box()
        m.clock = { b.t }
        m.injectedReason = { b.injected }
        m.onConfirm = { id, ok in b.answers.append((id, ok)) }
        m.onLog = { b.log.append($0.text) }
        m.requestConfirm(id: "c1", summary: "Press Send", countdown: 10)
        return (m, b)
    }

    /// The user's pointer arrives on the pill at `at` and stays there.
    func rest(_ m: BuddyModel, _ b: Box, at t: Double) {
        b.t = t
        m.hoverConfirm(true)
    }

    @Test func nowIgnoresTheFirstSecond() {
        let (m, b) = model()
        rest(m, b, at: 100)  // resting on it from the start
        b.t = 100.9
        m.answerConfirm(true, source: .click)
        #expect(m.confirm != nil && b.answers.isEmpty)  // still waiting for the user
        #expect(b.log == ["confirmation c1: approval by click ignored: it came less than 1.0 s after the pill appeared"])
        b.t = 101
        m.answerConfirm(true, source: .click)
        #expect(m.confirm == nil && b.answers.count == 1 && b.answers[0] == ("c1", true))
    }

    @Test func inputFreefallPostedNeverApproves() {
        for reason in ["the event was posted by Freefall", "Freefall was posting input"] {
            let (m, b) = model()
            b.t = 105
            b.injected = reason
            for source in [BuddyModel.ConfirmSource.click, .key, .accessibility, .program] {
                m.answerConfirm(true, source: source)
            }
            #expect(m.confirm != nil && b.answers.isEmpty)
            #expect(b.log.count == 4 && b.log.allSatisfy { $0.hasSuffix("ignored: \(reason)") })
            // A "no" always counts, whatever sent it.
            m.answerConfirm(false, source: .key)
            #expect(m.confirm == nil && b.answers.count == 1 && b.answers[0] == ("c1", false))
        }
    }

    @Test func everyApprovalIsLoggedWithItsSource() {
        for (source, words) in [(BuddyModel.ConfirmSource.click, "click"), (.key, "key"),
                                (.accessibility, "accessibility action")] {
            let (m, b) = model()
            rest(m, b, at: 100)
            b.t = 101
            m.answerConfirm(true, source: source)
            #expect(b.log == ["confirmation c1 approved (\(words))"])
            #expect(b.answers.count == 1 && b.answers[0].1)
        }
        // A cancel is not an approval: nothing to log.
        let (m, b) = model()
        m.answerConfirm(false)
        #expect(b.log.isEmpty)
    }

    // MARK: The pointer rests on the pill before a click counts

    /// #366 on FixtureApp: the pill stops just below the pointer, and a
    /// trackpad click on its way to the window underneath landed on Now 1.6 s
    /// after the pill appeared and typed a risky line nobody approved.
    @Test func aClickOnItsWayThroughNeverApproves() {
        let (m, b) = model()
        b.t = 101.6
        m.answerConfirm(true, source: .click)  // the pointer never rested on the pill
        rest(m, b, at: 101.6)
        b.t = 101.9
        m.answerConfirm(true, source: .click)  // crossed onto it 0.3 s ago
        m.answerConfirm(true, source: .key)
        #expect(m.confirm != nil && b.answers.isEmpty)
        #expect(b.log == [
            "confirmation c1: approval by click ignored: the pointer was not resting on the pill",
            "confirmation c1: approval by click ignored: the pointer rested on the pill less than 0.8 s",
            "confirmation c1: approval by key ignored: the pointer rested on the pill less than 0.8 s",
        ])
        b.t = 102.4  // rested 0.8 s: now it counts
        m.answerConfirm(true, source: .click)
        #expect(m.confirm == nil && b.answers.count == 1 && b.answers[0] == ("c1", true))
    }

    /// A fast move off the pill may never deliver the hover exit. The
    /// overlay's pointer poll ends the rest instead, so coming back and
    /// clicking at once is refused.
    @Test func aFastMoveOffThePillEndsTheRestWithoutAnExitEvent() {
        let (m, b) = model()
        rest(m, b, at: 101)
        b.t = 102  // rested 1 s: a click now would count
        #expect(m.confirm!.armed(at: b.t))
        m.pointerPolled(overPill: true)  // still on it: the rest goes on
        #expect(m.confirm!.armed(at: b.t))
        m.pointerPolled(overPill: false)  // left fast: no hover exit arrived
        b.t = 102.1
        m.hoverConfirm(true)  // back on the pill
        m.answerConfirm(true, source: .click)  // and a click at once
        #expect(m.confirm != nil && b.answers.isEmpty)
        #expect(b.log.last == "confirmation c1: approval by click ignored: the pointer rested on the pill less than 0.8 s")
    }

    @Test func leavingThePillRestartsTheRest() {
        let (m, b) = model()
        rest(m, b, at: 101)
        b.t = 101.5
        m.hoverConfirm(false)
        rest(m, b, at: 101.6)
        b.t = 102.2  // 1.2 s since the first arrival, 0.6 s since the second
        #expect(!m.confirm!.armed(at: b.t))
        m.answerConfirm(true, source: .click)
        #expect(b.answers.isEmpty)
        b.t = 102.4
        #expect(m.confirm!.armed(at: b.t))
        m.answerConfirm(true, source: .click)
        #expect(b.answers.count == 1 && b.answers[0].1)
    }

    /// Condition 1: a pointer move Freefall's executor posts never counts
    /// toward the rest. It neither starts one nor continues one: the rest
    /// starts again from the user's next move.
    @Test func pointerMovesFreefallPostsNeverCountTowardTheRest() {
        let (m, b) = model()
        // The executor moves the pointer onto the pill and leaves it there.
        b.injected = "Freefall was posting input"
        rest(m, b, at: 101)
        #expect(m.confirm!.restStart == nil)
        #expect(m.confirm!.hoverStart == 101)  // the countdown still pauses
        b.injected = nil
        b.t = 105  // the pointer sat there 4 s, but nobody moved it
        #expect(!m.confirm!.armed(at: b.t))
        m.answerConfirm(true, source: .click)
        #expect(b.answers.isEmpty && b.log.last?.hasSuffix("the pointer was not resting on the pill") == true)

        // The user moves onto the pill; 0.5 s in, the executor moves it again.
        rest(m, b, at: 106)
        b.injected = "the event was posted by Freefall"
        rest(m, b, at: 106.5)
        #expect(m.confirm!.restStart == nil)
        b.injected = nil
        b.t = 107  // 1 s since the user's move, but the executor's move broke it
        m.answerConfirm(true, source: .click)
        #expect(b.answers.isEmpty)
        // The rest counts again from the user's next move.
        rest(m, b, at: 107.1)
        b.t = 107.9
        m.answerConfirm(true, source: .click)
        #expect(b.answers.count == 1 && b.answers[0] == ("c1", true))
    }

    /// Condition 2: a no never waits on the rest (nor on the first second):
    /// Cancel, Esc and the time-out answer no at once, with no pointer on
    /// the pill.
    @Test func aNoNeverWaitsOnTheRest() {
        for source in [BuddyModel.ConfirmSource.click, .key, .program] {  // Cancel, Esc, a state change
            let (m, b) = model()
            m.answerConfirm(false, source: source)  // at the instant the pill appears
            #expect(m.confirm == nil && b.answers.count == 1 && b.answers[0] == ("c1", false))
        }
        // While the pointer is still moving onto the pill, or Freefall is posting.
        let (m, b) = model()
        rest(m, b, at: 100.1)
        b.injected = "Freefall was posting input"
        m.answerConfirm(false, source: .click)
        #expect(b.answers.count == 1 && b.answers[0] == ("c1", false))
        // The time-out: nobody rested on the pill and the countdown runs out.
        let (m2, b2) = model()
        m2.advance(pointer: .zero, now: m2.confirm!.start + 10.1)
        #expect(m2.confirm == nil && b2.answers.count == 1 && b2.answers[0] == ("c1", false))
    }

    /// VoiceOver's "Do it now" has no pointer: it waits only the first second.
    @Test func theAccessibilityActionNeedsNoRest() {
        let (m, b) = model()
        b.t = 101
        m.answerConfirm(true, source: .accessibility)
        #expect(b.answers.count == 1 && b.answers[0] == ("c1", true))
    }

    /// Return still on its way from the agent's typed line must not press Now:
    /// the pill has Esc for Cancel and no default action. (Read from the
    /// source: SwiftUI does not expose a view's shortcuts.)
    @Test func nowHasNoReturnShortcut() throws {
        let file = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("Sources/FreefallClient/UI/BuddyViews.swift")
        let source = try String(contentsOf: file, encoding: .utf8)
        let start = try #require(source.range(of: "public struct ConfirmPill: View {"))
        let end = try #require(source.range(of: "struct PillTextButton", range: start.upperBound..<source.endIndex))
        let pill = String(source[start.lowerBound..<end.lowerBound])
        #expect(!pill.contains(".defaultAction"))
        #expect(pill.contains(".keyboardShortcut(.cancelAction)"))
    }

    // MARK: Freefall's own input

    @Test func theExecutorMarksTheTimeItActs() {
        let tracker = InjectedInput()
        var t = 50.0
        tracker.clock = { t }
        #expect(!tracker.posting)
        tracker.begin()
        #expect(tracker.posting)
        tracker.begin()
        tracker.end()
        #expect(tracker.posting)  // the outer one still runs
        tracker.end()
        t += InjectedInput.grace / 2
        #expect(tracker.posting)  // events still in flight
        t += InjectedInput.grace
        #expect(!tracker.posting)
    }

    @Test func anExecutedLineCountsAsPosting() {
        let tracker = InjectedInput()
        var t = 50.0
        tracker.clock = { t }
        let e = Executor(mode: .drive, poster: RecordingPoster())
        e.injected = tracker
        _ = e.execute(.press(keys: ["return"]), mapping: nil)
        #expect(tracker.posting)
        t += 1
        #expect(!tracker.posting)
    }

    @Test func ourTagIsRecognised() throws {
        let tagged = try #require(CGEvent(keyboardEventSource: nil, virtualKey: 36, keyDown: true))
        tagged.setIntegerValueField(.eventSourceUserData, value: Freefall.eventTag)
        let plain = try #require(CGEvent(keyboardEventSource: nil, virtualKey: 36, keyDown: true))
        #expect(InjectedInput.isOurs(tagged))
        #expect(!InjectedInput.isOurs(plain))
        #expect(!InjectedInput.isOurs(nil))
    }

    @Test func theOverlayDropsKeysAndClicksFreefallPosted() throws {
        let key = try #require(CGEvent(keyboardEventSource: nil, virtualKey: 36, keyDown: true))
        let click = try #require(CGEvent(mouseEventSource: nil, mouseType: .leftMouseDown,
                                         mouseCursorPosition: CGPoint(x: 10, y: 10), mouseButton: .left))
        for (type, event) in [(NSEvent.EventType.keyDown, key), (.leftMouseDown, click)] {
            #expect(!OverlayPanel.dropsInjected(type, event), "a user's \(type) goes through")
            event.setIntegerValueField(.eventSourceUserData, value: Freefall.eventTag)
            #expect(OverlayPanel.dropsInjected(type, event), "Freefall's own \(type) is dropped")
        }
        for type in [NSEvent.EventType.keyUp, .leftMouseUp, .rightMouseDown, .otherMouseUp, .flagsChanged] {
            #expect(OverlayPanel.dropsInjected(type, key))
        }
    }
}
