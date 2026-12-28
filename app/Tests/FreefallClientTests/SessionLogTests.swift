import Foundation
import FreefallCore
import Testing
@testable import FreefallClient

/// What the unified log can show of a session line.
@Suite struct SessionLogTests {
    let url = URL(string: "ws://127.0.0.1:8765/v1/session?token=sekrit-token-value")!

    @Test func userContentIsNeverPublic() {
        let content = "open ~/Documents/payslip.pdf and paste hunter2"
        let (shown, hidden) = SessionLog.fields("capture failed for \(content)", url: url)
        #expect(shown == "capture failed for …")
        #expect(hidden == "capture failed for \(content)")
    }

    @Test func urlSecretsAreScrubbedFromBothHalves() {
        let (shown, hidden) = SessionLog.fields("closed \("sekrit-token-value") \(public: url.absoluteString)", url: url)
        #expect(!shown.contains("sekrit") && hidden?.contains("sekrit") == false)
    }

    @Test func onlyAnIDShapedIDIsPublic() {
        let ids = ["c_000000000012", "c1", "my secret words", "hunter2x"]
        #expect(SessionLog.fields("nack \(ids: ids)", url: nil).shown == "nack [c_000000000012, c1, …, …]")
    }

    @MainActor @Test func connectedModeAndCommandNotesArePublic() {
        let s = ClientSession(config: SessionConfig())
        var lines = [LogLine]()
        s.events.log = { lines.append($0) }
        s.opened()
        let cmd = WireCommand(cmdID: "c_000000000001", line: "type hunter2", frameSeq: nil, mode: "drive")
        var out = ExecOutcome(ok: false, error: "off_target_window: blocked by another app's window", via: "none")
        out.localNote = Executor.offTarget(app: "FixtureApp",
                                           blocker: StackedWindow(x: 0, y: 0, w: 1, h: 1, isTarget: false, owner: "Slack")).localNote
        s.inFlight = cmd
        s.finish(cmd, out)
        let shown = lines.map { SessionLog.fields($0, url: url).shown }
        #expect(shown.contains("connected to brain, mode \(s.config.mode.rawValue)"))
        #expect(shown.contains("cmd c_000000000001: Blocked by …"))
        #expect(!shown.contains { $0.contains("Slack") || $0.contains("hunter2") })
        #expect(lines.map(\.text).contains("cmd c_000000000001: Blocked by Slack"))
        s.close()
    }
}
