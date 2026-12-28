import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Private mode before the capture binds a process, or after it stops: AX
/// answers and state reports read no process at all, never the first one
/// with the target's name (public #3209).
@Suite struct PrivateUnboundTests {
    final class Box<T> { var value: T; init(_ v: T) { value = v } }

    func session(private isPrivate: Bool) -> (ClientSession, Box<[Envelope]>, Box<[String]>) {
        var cfg = SessionConfig()
        cfg.mode = .dryRun
        cfg.captureEnabled = false
        cfg.inputTap = false
        cfg.targetApp = "PrivateTestTarget"
        cfg.captureMode = isPrivate ? .app : .screen
        let s = ClientSession(config: cfg)
        #expect(s.config.isPrivate == isPrivate && s.capturer == nil)
        let sent = Box<[Envelope]>([])
        s.connection.sentTap = { sent.value.append($0) }
        let lock = NSLock()
        let reads = Box<[String]>([])
        func note(_ what: String) { lock.lock(); reads.value.append(what); lock.unlock() }
        s.appForAX = { t, _ in note("ax \(t ?? "-")"); return nil }
        s.processByName = { t in note("by name \(t)"); return 4242 }
        s.readFocusContainer = { _ in note("focus container"); return nil }
        return (s, sent, reads)
    }

    func object(_ env: Envelope?) -> [String: JSONValue] {
        if case .object(let o)? = env?.data { return o }
        return [:]
    }

    @Test func anAXQueryIsAnsweredEmptyAndReadsNoProcess() {
        let (s, sent, reads) = session(private: true)
        s.answerAX(AXQuery(query_id: "q1", app: "Finder"))
        let result = sent.value.first { $0.type == EventType.axResult }
        let o = object(result)
        #expect(o["query_id"] == .string("q1"))
        #expect(o["elements"] == .array([]))
        #expect(o["app"] == nil || o["app"] == .null)
        // Nothing went to the AX queue: no read can arrive later either.
        s.axWork.sync {}
        #expect(reads.value.isEmpty, "\(reads.value)")
    }

    @Test func aStateReportNamesNoProcessByTheTargetsName() {
        let (s, sent, reads) = session(private: true)
        s.publishState(force: true)
        let state = object(sent.value.last { $0.type == EventType.clientState })
        #expect(!state.isEmpty)
        #expect(state["frontmost_app"] == nil || state["frontmost_app"] == .null)
        #expect(state["ax_focus"] == nil || state["ax_focus"] == .null)
        #expect(!reads.value.contains { $0.hasPrefix("by name") || $0.hasPrefix("ax ") }, "\(reads.value)")
    }

    @Test func reportStateNowReadsNoProcessEither() {
        let (s, sent, reads) = session(private: true)
        var done = false
        s.reportStateNow { done = true }
        #expect(done)
        #expect(sent.value.contains { $0.type == EventType.clientState })
        #expect(reads.value.isEmpty, "\(reads.value)")
    }

    /// Outside Private mode the target is still found by name.
    @Test func withoutPrivateModeTheTargetIsFoundByName() {
        let (s, _, reads) = session(private: false)
        s.publishState(force: true)
        #expect(reads.value.contains("by name PrivateTestTarget"), "\(reads.value)")
    }
}
