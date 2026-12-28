import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Regression: without Input Monitoring macOS can return an input tap that is
/// disabled. It hears no Esc and no takeover, so it must count as no tap.
@Suite struct InputTapStartTests {
    /// A plain port in place of a real tap: needs no permission, hears nothing.
    static func tap(_ clock: SessionClock, enabled: Bool) -> UserInputTap {
        let t = UserInputTap(clock: clock)
        t.createTap = { _, _ in CFMachPortCreate(nil, { _, _, _, _ in }, nil, nil) }
        t.isEnabled = { _ in enabled }
        return t
    }

    @MainActor @Test func aDisabledTapFailsToStartAndIsRemoved() {
        let t = Self.tap(SessionClock(), enabled: false)
        #expect(!t.start())
        #expect(t.error != nil)
        #expect(t.tap == nil && t.source == nil)
    }

    @MainActor @Test func anEnabledTapStarts() {
        let t = Self.tap(SessionClock(), enabled: true)
        #expect(t.start())
        #expect(t.error == nil && t.tap != nil)
        t.stop()
    }

    @MainActor @Test func driveNeverConnectsWithADisabledTap() {
        var cfg = SessionConfig()
        cfg.brainURL = URL(string: "ws://127.0.0.1:9/v1/session")!  // nothing listens here
        cfg.mode = .drive
        cfg.driveConsent = true
        cfg.captureEnabled = false
        let session = ClientSession(config: cfg)
        session.makeTap = { Self.tap($0, enabled: false) }
        var asked: [String] = []
        session.requestPostAccess = { asked.append("post"); return true }
        session.requestListenAccess = { asked.append("listen"); return false }
        var why: String?
        session.events.disconnected = { why = $0 }
        session.start()
        #expect(why == "Drive requires Input Monitoring")
        // Drive asked for posting, then (the tap failed) for Input Monitoring,
        // so macOS lists Freefall there (public #2862, #2379).
        #expect(asked == ["post", "listen"])
        #expect(session.connection.task == nil)
        session.close()
    }

    /// Background never asks for either (no prompt outside Drive).
    @MainActor @Test func backgroundAsksForNothing() {
        var cfg = SessionConfig()
        cfg.brainURL = URL(string: "ws://127.0.0.1:9/v1/session")!
        cfg.mode = .background
        cfg.captureEnabled = false
        let session = ClientSession(config: cfg)
        session.makeTap = { Self.tap($0, enabled: false) }
        var asked: [String] = []
        session.requestPostAccess = { asked.append("post"); return true }
        session.requestListenAccess = { asked.append("listen"); return true }
        session.start()
        #expect(asked.isEmpty)
        session.close()
    }

    /// CGRequestPostEventAccess and CGRequestListenEventAccess run only when
    /// the preflight says no (public #2379: the app only ever preflighted).
    @Test func accessIsRequestedOnlyWhenThePreflightSaysNo() {
        for (preflight, granted) in [(false, false), (false, true), (true, true)] {
            var requests = 0
            let post = CGEventPoster.ensurePostAccess(preflight: { preflight }, request: { requests += 1; return granted })
            #expect(post == (preflight || granted))
            let listen = UserInputTap.ensureListenAccess(preflight: { preflight }, request: { requests += 1; return granted })
            #expect(listen == (preflight || granted))
            #expect(requests == (preflight ? 0 : 2))
        }
    }
}
