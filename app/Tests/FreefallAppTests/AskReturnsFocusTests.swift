import AppKit
import Foundation
import Testing
@testable import FreefallApp
@testable import FreefallClient
@testable import FreefallCore

/// Drive: the command box makes Freefall the active app, so the first key
/// line of a task went to Freefall, not the app the user was in (a real-task
/// set: all 47 Drive cases that acted had Freefall in front at their first
/// action). An ask from the box now closes it and brings that app forward
/// first, and the ask goes to the brain only once it is in front (or after a
/// short wait), after a fresh state report. No app is activated here: the
/// front app, activation and timing are seams.
@MainActor
@Suite(.serialized) struct AskReturnsFocusTests {
    static let freefall: pid_t = 900
    static let safari: pid_t = 501
    static let safariID = ProcessIdentity(pid: safari, startSec: 1, startUsec: 0)

    final class Probe {
        var front: pid_t? = AskReturnsFocusTests.safari
        var activated: [pid_t] = []
        var closed = 0
        var sent: [(text: String, front: pid_t?)] = []
        var polls = 0
        var now = Date(timeIntervalSince1970: 0)
        /// The app comes forward after this many polls once activated.
        var comesForwardAfter = 0
        var alive = true
        /// Runs at each poll, before the check (a stop or a new session meanwhile).
        var onPoll: (() -> Void)?
    }

    func makeState(_ mode: InputMode, _ suite: String) -> (AppState, Probe, UserDefaults) {
        KeychainStore.service = "ai.freefall.ask-returns-focus-tests"
        let store = UserDefaults(suiteName: suite)!
        store.removePersistentDomain(forName: suite)
        let s = AppState(store: store)
        s.keyIsSaved = { _ in false }
        s.provider = "OpenAI"
        s.model = "gpt-6-luna"
        s.captureMode = .screen
        s.consent = Disclosure.Consent(accepted: Set(s.recipients(includeLive: true)))
        s.startAudioWatch = { _ in { } }
        s.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .denied) }
        s.recordReadiness = { _ in }
        var config = SessionConfig()
        config.mode = mode
        config.driveConsent = mode == .drive
        s.session = ClientSession(config: config)
        s.status = .connected

        let p = Probe()
        s.ownPID = Self.freefall
        s.frontmostPID = { p.front }
        s.processIdentity = { pid in pid == Self.safari && p.alive ? Self.safariID : nil }
        s.activateApp = { pid in
            p.activated.append(pid)
            if p.comesForwardAfter == 0 { p.front = pid }
            return true
        }
        s.closeCommandBox = { p.closed += 1 }
        s.sendAsk = { _, text, _ in p.sent.append((text, p.front)) }
        s.focusReturnClock = { p.now }
        s.focusReturnAfter = { delay, run in
            p.polls += 1
            p.now = p.now.addingTimeInterval(delay)
            p.onPoll?()
            if p.comesForwardAfter > 0, p.polls >= p.comesForwardAfter, let a = p.activated.last { p.front = a }
            run()
        }
        return (s, p, store)
    }

    /// The box opens over Safari, Freefall becomes active, the user asks.
    func openBoxOverSafari(_ s: AppState, _ p: Probe) {
        p.front = Self.safari
        s.noteBoxOpening()
        p.front = Self.freefall  // NSApp.activate for the box
    }

    @Test func aDriveAskGivesTheKeyboardBackBeforeItIsSent() {
        let (s, p, store) = makeState(.drive, "ai.freefall.ask-returns-focus-1")
        defer { store.removePersistentDomain(forName: "ai.freefall.ask-returns-focus-1") }
        openBoxOverSafari(s, p)
        s.draft = "open a new tab"
        s.ask("open a new tab")
        #expect(p.closed == 1)
        #expect(p.activated == [Self.safari])
        #expect(p.sent.count == 1 && p.sent.first?.text == "open a new tab")
        #expect(p.sent.first?.front == Self.safari, "the first line is planned with Safari in front")
        #expect(s.draft.isEmpty)
    }

    @Test func theAskWaitsUntilTheAppIsInFront() {
        let (s, p, store) = makeState(.drive, "ai.freefall.ask-returns-focus-2")
        defer { store.removePersistentDomain(forName: "ai.freefall.ask-returns-focus-2") }
        openBoxOverSafari(s, p)
        p.comesForwardAfter = 3
        s.ask("press cmd+t")
        #expect(p.polls == 3)
        #expect(p.sent.count == 1 && p.sent.first?.front == Self.safari)
    }

    @Test func anAppThatNeverComesForwardStillGetsTheAskAfterTheWait() {
        let (s, p, store) = makeState(.drive, "ai.freefall.ask-returns-focus-3")
        defer { store.removePersistentDomain(forName: "ai.freefall.ask-returns-focus-3") }
        openBoxOverSafari(s, p)
        p.comesForwardAfter = 10_000
        s.ask("press cmd+t")
        #expect(p.sent.count == 1, "the ask is never dropped")
        #expect(p.now.timeIntervalSince1970 >= s.focusReturnWait)
        #expect(p.polls <= Int((s.focusReturnWait / s.focusReturnPoll).rounded(.up)) + 1)
    }

    @Test func anAppThatQuitIsNotActivatedAndTheAskGoesOut() {
        let (s, p, store) = makeState(.drive, "ai.freefall.ask-returns-focus-4")
        defer { store.removePersistentDomain(forName: "ai.freefall.ask-returns-focus-4") }
        openBoxOverSafari(s, p)
        p.alive = false  // quit, or its pid now belongs to another process
        s.ask("press cmd+t")
        #expect(p.activated.isEmpty)
        #expect(p.closed == 1 && p.sent.count == 1)
    }

    @Test func backgroundAndDryRunKeepTheBoxAndTheKeyboard() {
        for mode in [InputMode.background, .dryRun] {
            let suite = "ai.freefall.ask-returns-focus-5-\(mode.rawValue)"
            let (s, p, store) = makeState(mode, suite)
            defer { store.removePersistentDomain(forName: suite) }
            openBoxOverSafari(s, p)
            s.ask("scroll down")
            #expect(p.closed == 0 && p.activated.isEmpty, "\(mode)")
            #expect(p.sent.isEmpty, "\(mode): sent straight to the session, as before")
            #expect(s.draft.isEmpty, "\(mode): the ask went out")
        }
    }

    /// The box opened by the shortcut is a non-activating panel: Safari stays
    /// in front while the box has the keyboard. A Drive ask closes the box
    /// first (else the first key line types into it) and goes out after a
    /// state report; no app is activated. Other modes keep the box.
    @Test func anAskFromTheNonActivatingBoxClosesItFirst() {
        for mode in [InputMode.drive, .background, .dryRun] {
            let suite = "ai.freefall.ask-returns-focus-panel-\(mode.rawValue)"
            let (s, p, store) = makeState(mode, suite)
            defer { store.removePersistentDomain(forName: suite) }
            p.front = Self.safari
            s.noteBoxOpening()
            var keyed = true
            s.commandBoxHasKeyboard = { keyed }
            s.closeCommandBox = { p.closed += 1; keyed = false }
            s.ask("open a new tab")
            #expect(p.activated.isEmpty && p.front == Self.safari, "\(mode)")
            if mode == .drive {
                #expect(p.closed == 1 && !keyed)
                #expect(p.sent.map(\.text) == ["open a new tab"] && p.sent.first?.front == Self.safari)
            } else {
                #expect(p.closed == 0 && keyed && p.sent.isEmpty, "\(mode): sent straight to the session, as before")
            }
            #expect(s.draft.isEmpty, "\(mode)")
        }
    }

    /// Once the user's app is in front, a later ask leaves the keyboard alone.
    @Test func anAskWithTheUsersAppInFrontDoesNotMoveTheKeyboard() {
        let (s, p, store) = makeState(.drive, "ai.freefall.ask-returns-focus-6")
        defer { store.removePersistentDomain(forName: "ai.freefall.ask-returns-focus-6") }
        openBoxOverSafari(s, p)
        s.ask("press cmd+t")
        #expect(p.front == Self.safari)
        s.ask("press cmd+w")
        #expect(p.activated == [Self.safari])
        #expect(p.sent.count == 1, "the second ask went straight to the session")
    }

    /// The floating window: the user clicks into Safari, then back into the
    /// window (no box-opening path runs). The note follows the last app other
    /// than Freefall that became active.
    @Test func aClickBackIntoTheFloatingWindowStillGivesTheKeyboardBack() {
        let (s, p, store) = makeState(.drive, "ai.freefall.ask-returns-focus-7")
        defer { store.removePersistentDomain(forName: "ai.freefall.ask-returns-focus-7") }
        openBoxOverSafari(s, p)
        p.front = Self.safari
        s.appActivated(Self.safari)
        p.front = Self.freefall
        s.appActivated(Self.freefall)  // Freefall itself is never noted
        #expect(s.appBeforeBox == Self.safariID)
        s.ask("press cmd+t")
        #expect(p.activated == [Self.safari] && p.sent.first?.front == Self.safari)
    }

    /// Esc twice during the wait: the ask is not sent (that would start the
    /// task again); the request goes back into the field.
    @Test func aStopDuringTheWaitPutsTheRequestBack() {
        let (s, p, store) = makeState(.drive, "ai.freefall.ask-returns-focus-8")
        defer { store.removePersistentDomain(forName: "ai.freefall.ask-returns-focus-8") }
        openBoxOverSafari(s, p)
        p.comesForwardAfter = 2
        p.onPoll = { s.session?.userStop() }
        s.ask("press cmd+t")
        #expect(p.sent.isEmpty)
        #expect(s.draft == "press cmd+t")
    }

    /// A new session during the wait gets the ask the usual way, never dropped.
    @Test func aNewSessionDuringTheWaitGetsTheAsk() {
        let (s, p, store) = makeState(.drive, "ai.freefall.ask-returns-focus-9")
        defer { store.removePersistentDomain(forName: "ai.freefall.ask-returns-focus-9") }
        openBoxOverSafari(s, p)
        p.comesForwardAfter = 2
        p.onPoll = {
            var c = SessionConfig()
            c.mode = .drive
            s.session = ClientSession(config: c)
            s.status = .connecting  // so the test starts no brain
        }
        s.ask("press cmd+t")
        #expect(p.sent.isEmpty)
        #expect(s.pendingText.map(\.text) == ["press cmd+t"])
    }

    /// The box closes only on submit: a half-typed request stays as it was.
    @Test func notingAppsNeverTouchesTheDraft() {
        let (s, p, store) = makeState(.drive, "ai.freefall.ask-returns-focus-10")
        defer { store.removePersistentDomain(forName: "ai.freefall.ask-returns-focus-10") }
        s.draft = "open the rep"
        openBoxOverSafari(s, p)
        s.appActivated(Self.safari)
        #expect(s.draft == "open the rep" && p.closed == 0)
    }
}
