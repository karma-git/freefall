import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore
@testable import FreefallApp

/// After a lost connection the companion recovers by itself: it says so in a
/// few words (40 characters at most), the card has the whole reason, it
/// retries on its own and says when it is back or when it gave up. No socket
/// opens here: sessions are never started and the brain never runs.
@MainActor
struct CompanionRecoveryTests {
    /// An app whose brain "fails to start" on every retry, with retries run
    /// at once instead of after their delay.
    func app() -> (AppState, () -> Int, () -> [Double]) {
        let state = onboardingState()
        state.autoStartBrain = true
        state.brainURL = "ws://127.0.0.1:8765/v1/session"
        var starts = 0
        var delays: [Double] = []
        state.ensureBrain = { _, done in
            starts += 1
            done(.failed("The brain could not start."))
        }
        state.scheduleReconnect = { delay, work in
            delays.append(delay)
            work.perform()
        }
        return (state, { starts }, { delays })
    }

    /// A session that is wired like a real one but never started.
    func session(_ state: AppState) -> ClientSession {
        let s = ClientSession(config: SessionConfig())
        state.session = s
        state.wire(s)
        return s
    }

    @Test func aLostConnectionRetriesByItselfThenSaysItGaveUp() {
        let (state, starts, delays) = app()
        let s = session(state)
        state.status = .connected
        state.overlay.model.set(state: .working, text: "Working")

        s.events.disconnected("The network connection was lost.")

        // Every try ran on its own, backing off, and then it stopped.
        #expect(starts() == 5)
        #expect(delays() == [0.5, 1, 2, 4, 8])
        #expect(state.reconnectAttempt == 0)
        // The companion says it plainly and within its limit; the card has the reason.
        #expect(state.overlay.model.state == .error)
        #expect(state.overlay.model.labelText == "Can't reach the brain")
        #expect(state.answerIsProblem)
        #expect(state.answer?.contains("after 5 tries") == true)
        #expect(state.answer?.contains("The brain could not start.") == true)
    }

    @Test func comingBackSaysSo() {
        let (state, _, _) = app()
        state.ensureBrain = { _, _ in }  // the retry is still connecting
        let s = session(state)
        state.status = .connected
        s.events.disconnected("The network connection was lost.")
        #expect(state.reconnectAttempt == 1)
        #expect(state.overlay.model.labelText == "Lost the brain. Reconnecting")
        #expect(state.answer?.contains("The network connection was lost.") == true)

        let back = session(state)  // the retry's session opens
        back.events.connected(SessionCreated(session: "s2"))
        #expect(state.status == .connected && state.reconnectAttempt == 0)
        #expect(state.overlay.model.state == .done && state.overlay.model.labelText == "Back online")
        #expect(state.answerIsProblem && state.answer?.contains("connected to the brain again") == true)
    }

    @Test func aSessionRefusedBeforeItOpenedDoesNotLoop() {
        let (state, starts, _) = app()
        let s = session(state)
        state.status = .connecting  // never connected
        s.events.disconnected("Drive requires Input Monitoring")
        #expect(starts() == 0 && state.reconnectAttempt == 0)
        #expect(state.status == .unreachable("Drive requires Input Monitoring"))
        // The card names the switch, not the brain (public #2862).
        #expect(state.answerIsProblem && state.answer?.contains("Privacy & Security > Input Monitoring") == true)
    }

    /// Any other refusal says nothing about Input Monitoring.
    @Test func otherRefusalsDoNotNameInputMonitoring() {
        let (state, _, _) = app()
        let s = session(state)
        state.status = .connecting
        s.events.disconnected("closed (1006)")
        #expect(state.answer?.contains("Input Monitoring") != true)
    }

    @Test func aSessionClosedOnPurposeDoesNotRecover() {
        let (state, starts, _) = app()
        let old = session(state)
        state.status = .connected
        _ = session(state)  // replaced (a reconnect for a mode change)
        old.events.disconnected("closed (1000)")
        #expect(starts() == 0 && state.reconnectAttempt == 0 && state.status == .connected)
    }

    /// A model or key change restarts our own brain: the brain closes its
    /// socket on the way down, and that close must not read as a lost
    /// connection. The old session ends first, so no "Lost the brain" and no
    /// "Back online" over a restart the user asked for.
    @Test func restartingOurOwnBrainShowsNoLostConnection() {
        let (state, starts, _) = app()
        state.onboarded = true
        state.provider = "Local"
        state.model = "qwen3-vl:4b-instruct"
        state.consent = Disclosure.Consent(accepted: [])  // agreed that nothing leaves the Mac
        #expect(state.disclosureAccepted)
        var brainStarts = 0
        state.ensureBrain = { _, _ in brainStarts += 1 }  // the new brain is still starting
        state.brainIsRunning = { true }
        let old = session(state)
        old.events.connected(SessionCreated(session: "old"))
        state.showAnswer("84 × 36 = 3024")
        var stopped = false
        state.stopOwnBrain = { done in
            stopped = true
            old.events.disconnected("closed (1001)")  // the brain going away, as SIGTERM does
            done()
        }
        state.model = "qwen3-vl:8b-instruct"
        state.brainSettingsChanged()  // what Settings > Models does on a pick
        #expect(stopped && brainStarts == 1 && starts() == 0 && state.reconnectAttempt == 0)
        #expect(state.overlay.model.labelText != CompanionNotice.reconnecting(reason: "", attempt: 1, of: 5).short)
        #expect(state.answer == "84 × 36 = 3024" && !state.answerIsProblem, "the answer card stays")
        #expect(state.status == .connecting)
    }

    /// A brain that dies mid-task (kill -9, a crash) still shows it at once.
    @Test func aBrainKilledMidTaskStillShowsTheLostConnection() {
        let (state, _, _) = app()
        state.ensureBrain = { _, _ in }  // the retry is still connecting
        let s = session(state)
        s.events.connected(SessionCreated(session: "s1"))
        state.tasks = []
        TaskBook.update(TaskUpdated(taskID: "t", state: "active", title: "what is 84 times 36"),
                        session: "s1", mode: "drive", in: &state.tasks)
        s.events.disconnected("closed (1006)")
        #expect(state.reconnectAttempt == 1)
        #expect(state.overlay.model.labelText == "Lost the brain. Reconnecting")
        #expect(state.answerIsProblem && state.answer?.contains("lost its connection") == true)
        #expect(state.tasks.map(\.state) == ["stopped"])
    }

    @Test func aLongErrorFitsTheCompanionAndTheCardHasItAll() throws {
        let (state, _, _) = app()
        let s = session(state)
        state.showAnswer("The invoice total is 120 EUR.")
        #expect(!state.answerIsProblem)
        let message = "Task failed: ProviderError: HTTP 429 from api.example.com: rate limit reached for requests per minute"
        s.handle(try Envelope(type: EventType.error, ts: 0, data: JSONValue.from(ErrorEvent(code: "task", message: message))))
        #expect(state.answer == message + ". Wait a minute or pick another model." && state.answerIsProblem)
        // A short error is all on the companion: the answer stays.
        state.showAnswer("The invoice total is 120 EUR.")
        s.handle(try Envelope(type: EventType.error, ts: 0, data: JSONValue.from(ErrorEvent(code: "audio_empty", message: "No audio: hold the talk keys"))))
        #expect(state.answer == "The invoice total is 120 EUR." && !state.answerIsProblem)
    }
}

/// Public #1445 (folded into the #1359 fix): tasks belong to one brain
/// session. When it ends they are stopped, and a late update from it is ignored.
extension CompanionRecoveryTests {
    @Test func switchingFromGuideToDriveReconnectsBeforePushToTalk() {
        let state = onboardingState()
        state.driveConsent = true
        state.mode = .guide
        let first = session(state)
        state.status = .connected
        state.ensureBrain = { _, _ in }  // leave the new connection in progress

        state.mode = .drive
        #expect(state.effectiveMode == .drive)
        #expect(state.status == .connecting)
        first.events.disconnected("Old session closed")  // late, from the closed session
        #expect(state.status == .connecting)
        #expect(!state.live)
    }

    @Test func droppedSessionRetiresUnfinishedTasksAndIgnoresLateUpdates() {
        let (state, _, _) = app()
        let old = session(state)
        old.events.connected(SessionCreated(session: "old"))
        state.tasks = []
        for phase in ["active", "queued", "done"] {
            TaskBook.update(TaskUpdated(taskID: phase, state: phase, title: phase),
                            session: "old", mode: "drive", in: &state.tasks)
        }
        #expect(state.current != nil)
        old.events.disconnected("lost")
        #expect(state.current == nil)
        #expect(Set(state.tasks.map(\.state)) == ["done", "stopped"] && state.tasks.filter { $0.state == "stopped" }.count == 2)
        old.events.task(TaskUpdated(taskID: "active", state: "active", title: "late"))  // the dropped session, still current
        #expect(state.current == nil)
        let next = session(state)
        next.events.connected(SessionCreated(session: "next"))
        old.events.task(TaskUpdated(taskID: "active", state: "active", title: "late"))  // the replaced session
        #expect(state.current == nil)
        #expect(state.tasks.count == 3)
    }

    @Test func aModeChangeStopsTheOldSessionsTasks() {
        let state = onboardingState()
        state.ensureBrain = { _, _ in }
        let old = session(state)
        old.events.connected(SessionCreated(session: "old"))
        state.tasks = []
        TaskBook.update(TaskUpdated(taskID: "1", state: "active", title: "open Notes"), session: "old", mode: "background", in: &state.tasks)
        state.mode = state.mode == .guide ? .dryRun : .guide
        #expect(state.current == nil && state.tasks.map(\.state) == ["stopped"])
    }
}
