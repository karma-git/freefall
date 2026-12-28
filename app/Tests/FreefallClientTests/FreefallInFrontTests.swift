import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Drive with no shared app: a line about to post keys or clicks while
/// Freefall itself is in front (its command box, or macOS activating it
/// after the box asked) gives the keyboard back to the user's app first and
/// is refused with stale_target, so the brain plans it again with that app
/// in front. Nothing is posted and no app is activated here: the front app
/// and activation are seams, and the refused line never reaches the executor.
@Suite struct FreefallInFrontTests {
    static let own: pid_t = 900
    static let safari: pid_t = 501

    final class Probe {
        var front: pid_t? = FreefallInFrontTests.own
        var activated: [pid_t] = []
        var comesForward = true
    }

    @MainActor func session(_ mode: InputMode = .drive, target: String? = nil) -> (ClientSession, Probe) {
        var config = SessionConfig()
        config.mode = mode
        config.driveConsent = true
        config.targetApp = target
        let s = ClientSession(config: config)
        let p = Probe()
        s.ownPID = Self.own
        s.frontPID = { p.front }
        s.appToGiveBack = { Self.safari }
        s.activateApp = { pid in
            p.activated.append(pid)
            if p.comesForward { p.front = pid }
            return true
        }
        s.giveBackAfter = { _, run in run() }
        return (s, p)
    }

    @MainActor func run(_ s: ClientSession, _ line: String, mode: String = "drive") async -> ExecOutcome? {
        var got: ExecOutcome?
        s.events.commandDone = { _, out in got = out }
        s.queue = [WireCommand(cmdID: "c_1", line: line, mode: mode)]
        s.pump()
        // Only a guard against a hang: it ends when the line is done.
        let end = Date().addingTimeInterval(30)
        while got == nil && Date() < end { try? await Task.sleep(nanoseconds: 10_000_000) }
        return got
    }

    @MainActor @Test func aKeyLineWithFreefallInFrontGivesTheKeyboardBackAndPostsNothing() async {
        let (s, p) = session()
        let out = await run(s, "press cmd+t")
        #expect(out?.ok == false && out?.error == "stale_target")
        #expect(out?.observed["detail"]?.contains("Freefall was in front") == true)
        #expect(p.activated == [Self.safari] && p.front == Self.safari)
        #expect(s.executor.postedCount == 0)
    }

    @MainActor @Test func onlyLinesThatPostToTheFrontAppAreChecked() {
        let (s, _) = session()
        let parse = { (line: String) in CommandParser.parse(line)!.command! }
        for line in ["press cmd+t", "type \"hello\"", "click 10 10", "scroll 10 10 0 -3", "hold shift"] {
            #expect(s.freefallInFront(parse(line), backend: s.executor) == Self.safari, "\(line)")
        }
        for line in ["wait 100", "release all", "say \"hi\""] {
            #expect(s.freefallInFront(parse(line), backend: s.executor) == nil, "\(line)")
        }
    }

    @MainActor @Test func nothingChangesWhenTheUsersAppIsInFrontOrInOtherModes() {
        let parse = { (line: String) in CommandParser.parse(line)!.command! }
        let (s, p) = session()
        p.front = Self.safari
        #expect(s.freefallInFront(parse("press cmd+t"), backend: s.executor) == nil)
        let (bg, _) = session(.background)
        #expect(bg.freefallInFront(parse("press cmd+t"), backend: bg.executor) == nil)
        let (shared, _) = session(target: "Safari")
        #expect(shared.freefallInFront(parse("press cmd+t"), backend: shared.executor) == nil, "Private Drive brings the target forward itself")
        let (none, _) = session()
        none.appToGiveBack = { nil }
        #expect(none.freefallInFront(parse("press cmd+t"), backend: none.executor) == nil)
        #expect(s.freefallInFront(parse("press cmd+t"), backend: s.simulation) == nil, "dry-run posts nothing")
    }

    /// An app that will not come forward is not asked again for every line.
    @MainActor @Test func oneAttemptPerWindow() async {
        let (s, p) = session()
        p.comesForward = false
        s.giveBackWait = 0
        #expect(s.lastGiveBack == nil)
        let first = await run(s, "press cmd+t")
        #expect(first?.error == "stale_target" && p.activated == [Self.safari])
        // The attempt is on the session clock; the test sets that time, so a
        // runner that pauses for seconds cannot end the window early.
        #expect(s.lastGiveBack.map { $0 <= s.clock.now() } == true)
        let parse = { (line: String) in CommandParser.parse(line)!.command! }
        s.lastGiveBack = s.clock.now()
        #expect(s.freefallInFront(parse("press cmd+t"), backend: s.executor) == nil)
        // Once the window has passed, the app is asked again.
        s.lastGiveBack = s.clock.now() - ClientSession.giveBackEvery - 1
        #expect(s.freefallInFront(parse("press cmd+t"), backend: s.executor) == Self.safari)
    }

    /// The command box, a non-activating panel, has the keyboard while
    /// Safari is in front (the user opened it during a task): a key line
    /// closes the box and is refused with stale_target, nothing posted and
    /// no app activated. Click lines are left alone, and it is once per window.
    @MainActor @Test func aKeyLineWhileTheBoxHasTheKeyboardClosesItAndPostsNothing() async {
        let (s, p) = session()
        p.front = Self.safari
        var keyed = true
        var closed = 0
        s.commandBoxHasKeyboard = { keyed }
        s.closeCommandBox = { closed += 1; keyed = false }
        let parse = { (line: String) in CommandParser.parse(line)!.command! }
        for line in ["click 10 10", "scroll 10 10 0 -3", "wait 100"] {
            #expect(!s.boxHoldsKeys(parse(line), backend: s.executor), "\(line)")
        }
        #expect(!s.boxHoldsKeys(parse("press cmd+t"), backend: s.simulation), "dry-run posts nothing")
        let out = await run(s, "press cmd+t")
        #expect(out?.ok == false && out?.error == "stale_target")
        #expect(out?.observed["detail"]?.contains("command box had the keyboard") == true)
        #expect(closed == 1 && p.activated.isEmpty && s.executor.postedCount == 0)
        // Reopened at once: not closed again within the window. The test sets
        // the attempt time, so a runner that pauses cannot end the window early.
        #expect(s.lastGiveBack.map { $0 <= s.clock.now() } == true)
        keyed = true
        s.lastGiveBack = s.clock.now()
        #expect(!s.boxHoldsKeys(parse("type \"hi\""), backend: s.executor))
        // Once the window has passed, the box is closed again.
        s.lastGiveBack = s.clock.now() - ClientSession.giveBackEvery - 1
        #expect(s.boxHoldsKeys(parse("type \"hi\""), backend: s.executor))
    }
}
