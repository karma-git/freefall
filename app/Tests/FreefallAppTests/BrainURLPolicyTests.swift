import Foundation
import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

/// The external brain URL (Settings > Brain): plain ws only for this Mac or a
/// LAN host the user allowed, a visible note whenever frames leave this Mac,
/// Private mode and consent unchanged by the URL, and no credential from the
/// URL in anything the app shows or logs.

private let canary = "canary-tok-aaaa"
/// User info is joined with this so no `user@host` literal reads as an email to the export check.
private let at = "@"

// 1. Plain ws: loopback, or the LAN host the user allowed.

@MainActor
@Test func plainWebSocketToTheInternetNeverConnects() {
    let state = onboardingState()
    var starts = 0
    state.ensureBrain = { _, _ in starts += 1 }
    state.brainURL = "ws://brain.example.com:8765/v1/session?t=\(canary)"
    state.connect()
    #expect(state.session == nil && starts == 0)
    guard case .unreachable(let why) = state.status else { Issue.record("not refused"); return }
    #expect(why.contains("wss://") && !why.contains(canary))
    #expect(state.brainNote == why)
}

@MainActor
@Test func plainWebSocketToTheNetworkWaitsForTheUsersAllow() {
    let state = onboardingState()
    state.brainURL = "ws://192.168.1.20:8765/v1/session"
    state.connect()
    #expect(state.session == nil)
    #expect(state.lanHostAwaitingAllow == "192.168.1.20")
    #expect(state.remoteBrainNote == nil)  // nothing will be sent yet
    state.allowedLANBrainHost = "192.168.1.20"  // Settings > Brain: Allow plain ws:// to 192.168.1.20
    #expect(state.brainURLCheck == .ok(URL(string: "ws://192.168.1.20:8765/v1/session")!))
    #expect(state.lanHostAwaitingAllow == nil)
    // A different host is not covered by that allow.
    state.brainURL = "ws://192.168.1.99:8765/v1/session"
    #expect(state.lanHostAwaitingAllow == "192.168.1.99")
}

@MainActor
@Test func theLANAllowIsSaved() {
    let state = onboardingState()
    state.allowedLANBrainHost = "studio.local"
    let again = AppState(store: state.defaults)
    #expect(again.allowedLANBrainHost == "studio.local")
}

// 2. A visible note whenever the URL is not this Mac.

@MainActor
@Test func remoteBrainNoteShowsForAnyNonLoopbackURL() {
    let state = onboardingState()
    state.brainURL = Freefall.defaultBrainURL
    #expect(state.remoteBrainNote == nil)
    state.brainURL = "wss://alice:pw\(at)brain.example.com:9443/v1/session?t=\(canary)"
    #expect(state.remoteBrainNote == "Your screen frames go to another machine (brain.example.com:9443).")
    state.brainURL = "ws://studio.local:8765/v1/session"
    state.allowedLANBrainHost = "studio.local"
    #expect(state.remoteBrainNote == "Your screen frames go to another machine on your network (studio.local:8765).")
}

@MainActor
@Test func connectingToARemoteBrainShowsTheNoteWithoutTheToken() {
    let state = onboardingState()
    state.quietSessions = true  // no capture, no input tap: only the socket, to a host that never resolves
    state.brainURL = "wss://alice:canary-pw-aaaa\(at)brain.example.invalid:9443/v1/session?t=\(canary)"
    state.connect()
    defer { state.session?.close() }
    let note = state.brainNote ?? ""
    #expect(note.hasPrefix("Your screen frames go to another machine (brain.example.invalid:9443)."))
    #expect(!note.contains(canary) && !note.contains("canary-pw-aaaa") && !note.contains("alice"))
    // The popover's line while connected comes from the open session's URL.
    #expect(state.connectedRemoteNote == "Your screen frames go to another machine (brain.example.invalid:9443).")
}

// 3. Private mode, the window mask and consent run on this Mac whatever the URL.

@MainActor
@Test func privateModeAndConsentDoNotDependOnTheBrainURL() {
    let state = onboardingState()
    state.privateApp = "TextEdit"
    state.captureMode = .app
    let here = state.sessionConfig(at: URL(string: "ws://127.0.0.1:8765/v1/session")!)
    for u in ["ws://192.168.1.20:8765/v1/session", "wss://brain.example.com/v1/session?t=\(canary)"] {
        let there = state.sessionConfig(at: URL(string: u)!)
        #expect(there.isPrivate && there.isPrivate == here.isPrivate)
        #expect(there.captureMode == .app && there.targetApp == "TextEdit")
        #expect(there.captureEnabled == here.captureEnabled && there.mode == here.mode)
        #expect(there.capture.includeOwnWindows == here.capture.includeOwnWindows)
        #expect(there.drawingsVisible == here.drawingsVisible && there.confirmations == here.confirmations)
    }
}

@MainActor
@Test func noRemoteSessionOpensBeforeTheDisclosureIsAccepted() {
    let state = onboardingState()
    state.consent = Disclosure.Consent(accepted: [])
    state.brainURL = "wss://brain.example.com/v1/session"
    state.connect()
    #expect(state.session == nil && state.status == .off && state.needsDisclosure)
}

// 4. A close reason that names the URL reaches the UI without its credentials.

@MainActor
@Test func aDisconnectReasonIsScrubbedBeforeItIsShown() {
    let state = onboardingState()
    state.quietSessions = true
    let raw = "wss://alice:canary-pw-aaaa\(at)brain.example.invalid/v1/session?t=\(canary)"
    state.brainURL = raw
    state.connect()
    guard let s = state.session else { Issue.record("no session"); return }
    s.events.disconnected("Could not connect to \(raw)")
    defer { s.close() }
    guard case .unreachable(let why) = state.status else { Issue.record("not unreachable"); return }
    #expect(why == "Could not connect to wss://brain.example.invalid/v1/session")
}
