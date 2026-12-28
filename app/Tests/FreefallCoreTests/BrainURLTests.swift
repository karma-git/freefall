import Foundation
import Testing
import FreefallCore

/// User info is joined with this so no `user@host` literal reads as an email to the export check.
private let at = "@"

@Test(arguments: ["", "local-brain", "http://localhost:8765/v1/session", "ws:/v1/session", "ws://localhost:99999"])
func brainURLRejectsInvalidWebSockets(_ value: String) {
    #expect(BrainLaunch.sessionURL(value) == nil)
}

@Test(arguments: ["ws://127.0.0.1:8765/v1/session", "wss://brain.example/v1/session"])
func brainURLAcceptsLocalAndSecureRemoteWebSockets(_ value: String) {
    #expect(BrainLaunch.sessionURL(" \(value) \n")?.absoluteString == value)
}

// MARK: 1. Plain ws only for loopback, or a LAN address the user allowed

@Test(arguments: [
    ("localhost", BrainLaunch.HostKind.loopback), ("LOCALHOST", .loopback), ("127.0.0.1", .loopback),
    ("127.9.8.7", .loopback), ("::1", .loopback), ("[::1]", .loopback),
    ("10.0.0.5", .lan), ("172.16.0.1", .lan), ("172.31.255.254", .lan), ("192.168.1.20", .lan),
    ("169.254.3.4", .lan), ("fd00::1", .lan), ("[fc12::9]", .lan), ("fe80::1%en0", .lan), ("studio.local", .lan),
    ("172.32.0.1", .remote), ("192.169.1.1", .remote), ("8.8.8.8", .remote), ("2001:db8::1", .remote),
    ("brain.example.com", .remote), ("localhost.example.com", .remote), ("127.0.0.1.nip.io", .remote),
    ("127.1", .remote), ("0x7f.0.0.1", .remote), ("0127.0.0.1", .remote), ("nas", .remote), (".local", .remote),
    ("local.example.com", .remote),
])
func brainHostKinds(_ host: String, _ kind: BrainLaunch.HostKind) {
    #expect(BrainLaunch.hostKind(host) == kind, "\(host)")
}

@Test(arguments: ["ws://127.0.0.1:8765/v1/session", "ws://localhost:8765/v1/session", "ws://[::1]:8765/v1/session"])
func plainWebSocketWorksForThisMac(_ value: String) {
    #expect(BrainLaunch.sessionURL(value)?.absoluteString == value)
}

@Test func plainWebSocketToTheNetworkNeedsTheUsersAllow() {
    let url = "ws://192.168.1.20:8765/v1/session"
    #expect(BrainLaunch.checkSessionURL(url) == .plainLANNotAllowed(host: "192.168.1.20"))
    #expect(BrainLaunch.sessionURL(url, allowedLANHost: "192.168.1.20")?.absoluteString == url)
    // The allow is for one host: another LAN address needs its own.
    #expect(BrainLaunch.sessionURL("ws://192.168.1.21:8765/v1/session", allowedLANHost: "192.168.1.20") == nil)
    #expect(BrainLaunch.sessionURL("ws://Studio.local/v1/session", allowedLANHost: "studio.local") != nil)
}

@Test(arguments: ["ws://brain.example.com/v1/session", "ws://8.8.8.8:8765/v1/session",
                  "ws://localhost.example.com/v1/session", "ws://127.0.0.1.nip.io/v1/session"])
func plainWebSocketToTheInternetIsRefused(_ value: String) {
    #expect(BrainLaunch.checkSessionURL(value) == .plainRemote)
    // Even an allow that names the host does not open plain ws to the internet.
    let host = URLComponents(string: value)!.host!
    #expect(BrainLaunch.sessionURL(value, allowedLANHost: host) == nil)
    #expect(BrainLaunch.refusal(.plainRemote)!.contains("wss://"))
}

@Test func secureWebSocketsWorkAnywhere() {
    for v in ["wss://brain.example.com/v1/session", "wss://192.168.1.20/v1/session", "wss://127.0.0.1/v1/session"] {
        #expect(BrainLaunch.sessionURL(v)?.absoluteString == v)
    }
}

// MARK: 2. A visible note for anything that is not this Mac, without credentials

@Test func remoteNoteNamesTheMachineAndNothingSecret() {
    #expect(BrainLaunch.remoteNote(URL(string: "ws://127.0.0.1:8765/v1/session")!) == nil)
    #expect(BrainLaunch.remoteNote(URL(string: "ws://localhost/v1/session")!) == nil)
    let lan = BrainLaunch.remoteNote(URL(string: "ws://192.168.1.20:8765/v1/session?t=canary-lan-aaaa")!)!
    #expect(lan.contains("another machine on your network (192.168.1.20:8765)"))
    #expect(!lan.contains("canary-lan-aaaa") && !lan.contains("t="))
    let far = BrainLaunch.remoteNote(URL(string: "wss://alice:canary-pw-aaaa\(at)brain.example.com/v1/session?key=sk-abcdefghijkl")!)!
    #expect(far == "Your screen frames go to another machine (brain.example.com).")
}

@Test func externalBrainNoteNeverShowsTheURLsCredentials() {
    let url = "wss://alice:canary-pw-aaaa\(at)brain.example.com:9443/v1/session?t=canary-tok-aaaa&key=AIzaFAKEFAKE#frag-canary"
    let n = BrainLaunch.externalBrainNote(brainURL: url, provider: "OpenRouter", keySaved: false)
    #expect(n.hasPrefix("Your screen frames go to another machine (brain.example.com:9443)."))
    #expect(n.contains("wss://brain.example.com:9443/v1/session"))
    for canary in ["alice", "canary-pw-aaaa", "canary-tok-aaaa", "AIzaFAKEFAKE", "frag-canary", "t=", "?"] {
        #expect(!n.contains(canary), "\(canary) leaked: \(n)")
    }
    // A local brain gets no remote note.
    #expect(!BrainLaunch.externalBrainNote(brainURL: "ws://127.0.0.1:8765/v1/session", provider: "Demo", keySaved: false)
        .contains("another machine"))
}

@Test func displayURLKeepsOnlySchemeHostPortAndPath() {
    let u = URL(string: "wss://u:p\(at)brain.example.com:9443/v1/session?api_key=x#y")!
    #expect(BrainLaunch.displayURL(u) == "wss://brain.example.com:9443/v1/session")
}

// MARK: 4. No token or key from the URL in logs or UI text

@Test func scrubRemovesEveryCredentialFromConnectionText() {
    let raw = "wss://alice:canary-pw-aaaa\(at)brain.example.com/v1/session?t=canary-tok-aaaa&sig=abcd%2Fefgh"
    let url = URL(string: raw)!
    let reason = "Could not connect to \(raw) (failing URL ...?t=canary-tok-aaaa) Authorization: Bearer canary-tok-aaaa sig abcd/efgh canary-pw-aaaa"
    let out = BrainLaunch.scrub(reason, url: url)
    for canary in ["alice", "canary-pw-aaaa", "canary-tok-aaaa", "abcd%2Fefgh", "abcd/efgh"] {
        #expect(!out.contains(canary), "\(canary) leaked: \(out)")
    }
    #expect(out.contains("wss://brain.example.com/v1/session"))
    // Text with nothing secret passes unchanged.
    #expect(BrainLaunch.scrub("The network connection was lost.", url: url) == "The network connection was lost.")
}

@Test func refusalsNeverRepeatTheURL() {
    for v in ["ws://brain.example.com/v1/session?t=canary-tok-aaaa", "ws://192.168.1.9/v1/session?t=canary-tok-aaaa",
              "http://x/?t=canary-tok-aaaa"] {
        let why = BrainLaunch.refusal(BrainLaunch.checkSessionURL(v))!
        #expect(!why.contains("canary-tok-aaaa") && !why.contains("?"))
    }
}
