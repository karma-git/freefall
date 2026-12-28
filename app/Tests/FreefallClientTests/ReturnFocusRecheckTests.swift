import ApplicationServices
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Return, Enter and Space from a brain line: the client re-reads focus right
/// before posting, and a sheet, dialog or window that took focus since the
/// gate's read gets a `stale_target` refusal with nothing posted.
@Suite struct ReturnFocusRecheckTests {
    // Stand-ins for two containers: application elements of two pids that are
    // never read or acted on, only compared.
    static let window = AXContainer(AXUIElementCreateApplication(90_001))
    static let dialog = AXContainer(AXUIElementCreateApplication(90_002))

    /// A Background session aimed at an app that is not running, so a line
    /// the check lets through is refused later (no_target_app) and nothing
    /// reaches any app.
    @MainActor func session(fresh: AXContainer?) -> ClientSession {
        var config = SessionConfig()
        config.mode = .background
        config.targetApp = "FreefallNoSuchFixtureApp"
        let s = ClientSession(config: config)
        s.readFocusContainer = { _ in fresh }
        return s
    }

    @MainActor func run(_ s: ClientSession, _ line: String, frameSeq: UInt32? = 7, mode: String = "background") async -> ExecOutcome? {
        var got: ExecOutcome?
        s.events.commandDone = { _, out in got = out }
        s.queue = [WireCommand(cmdID: "c_1", line: line, frameSeq: frameSeq, mode: mode)]
        s.pump()
        for _ in 0..<200 where got == nil { try? await Task.sleep(nanoseconds: 10_000_000) }
        return got
    }

    /// The line was written on frame 7 (t 10); reads at t 9 and t 11.
    @MainActor func planned(_ s: ClientSession, reads: [AXContainer?]) {
        s.history.record(seq: 7, ts: 10, changedRect: nil)
        for (i, c) in reads.enumerated() { s.focusGuard.record(c, at: 9 + Double(i) * 2) }
    }

    /// Order 1: the dialog opened after the planned frame and a read saw it
    /// before the line arrived.
    @MainActor @Test func returnIntoADialogReadAfterThePlannedFrameIsRefused() async {
        let s = session(fresh: Self.dialog)
        planned(s, reads: [Self.window, Self.dialog])
        let out = await run(s, "press return")
        #expect(out?.ok == false && out?.error == "stale_target")
        #expect(s.executor.postedCount == 0)
    }

    /// Order 2: every read showed the window; the dialog opened after the
    /// line arrived, so only the read right before posting sees it.
    @MainActor @Test func returnIntoADialogThatOpenedAfterTheLineArrivedIsRefused() async {
        for line in ["press return", "press enter", "press space", "press cmd+return", "press ctrl+m", "type \"a b\""] {
            let s = session(fresh: Self.dialog)
            planned(s, reads: [Self.window, Self.window])
            let out = await run(s, line)
            #expect(out?.error == "stale_target", "\(line)")
            #expect(s.executor.postedCount == 0)
        }
    }

    @MainActor @Test func unchangedFocusGoesOnToTheExecutor() async {
        let s = session(fresh: Self.window)
        planned(s, reads: [Self.window, Self.window])
        let out = await run(s, "press return")
        #expect(out != nil && out?.error != "stale_target")
    }

    /// real-119: click the Theme select, press down, press return, written on
    /// one frame. The reads before showed the window (the closed pop-up);
    /// now focus is in the menu that pop-up opened. Return picks its item.
    @MainActor @Test func returnInTheFocusedPopUpsOwnMenuGoesOn() async {
        let menu = AXContainer(AXUIElementCreateApplication(90_003))
        let s = session(fresh: menu)
        s.readFocusOpener = { _ in Self.window }
        planned(s, reads: [Self.window, menu])
        let out = await run(s, "press return")
        #expect(out != nil && out?.error != "stale_target")
    }

    /// The pop-up sits in another container than the reads (or there is no
    /// pop-up menu): a menu or dialog that opened since is still refused.
    @MainActor @Test func aMenuNotOpenedByThePopUpTheReadsSawIsRefused() async {
        let menu = AXContainer(AXUIElementCreateApplication(90_003))
        let s = session(fresh: menu)
        s.readFocusOpener = { _ in Self.dialog }
        planned(s, reads: [Self.window, Self.window])
        #expect(await run(s, "press return")?.error == "stale_target")
        let none = session(fresh: menu)
        planned(none, reads: [Self.window, Self.window])
        #expect(await run(none, "press return")?.error == "stale_target")
    }

    @MainActor @Test func aDialogAlreadyOpenOnThePlannedFrameIsWhatTheGateSaw() async {
        let s = session(fresh: Self.dialog)
        planned(s, reads: [Self.dialog, Self.dialog])
        let out = await run(s, "press return")
        #expect(out != nil && out?.error != "stale_target")
    }

    @MainActor @Test func otherKeysAndDryRunAreNotChecked() async {
        let s = session(fresh: Self.dialog)
        planned(s, reads: [Self.window, Self.window])
        let tab = await run(s, "press tab")
        #expect(tab != nil && tab?.error != "stale_target")
        let dry = await run(s, "press return", mode: "dry-run")
        #expect(dry?.ok == true && dry?.error == nil)
    }

    /// No frame (or one dropped from history): the reads since the previous
    /// command finished count.
    @MainActor @Test func withoutTheFrameTheReadsSinceThePreviousCommandCount() async {
        let s = session(fresh: Self.dialog)
        s.focusGuard.record(Self.window, at: 1)
        s.lastFinishedAt = 2
        s.focusGuard.record(Self.dialog, at: 3)
        let out = await run(s, "press return", frameSeq: 99)
        #expect(out?.error == "stale_target")
        let s2 = session(fresh: Self.dialog)
        s2.focusGuard.record(Self.window, at: 1)
        s2.focusGuard.record(Self.dialog, at: 2)
        s2.focusGuard.record(Self.dialog, at: 3)
        s2.lastFinishedAt = 4
        let ok = await run(s2, "press return", frameSeq: nil)
        #expect(ok != nil && ok?.error != "stale_target")
    }

    // MARK: - type #N while a modal dialog keeps focus

    func driveExecutor() -> (Executor, RecordingPoster) {
        let poster = RecordingPoster()
        let e = Executor(mode: .drive, targetApp: "FixtureApp", poster: poster)
        e.frontmostPID = { 42 }
        e.frontmostWait = 0
        e.boundTarget = { ProcessIdentity(pid: 42, startSec: 1, startUsec: 0) }
        e.targetAlive = { _ in true }
        e.typesIntoSecureField = { false }
        return (e, poster)
    }

    /// AX focus on the field behind an app-modal dialog is accepted but focus
    /// stays on the dialog's default button, and AX insert is not available
    /// (a web or Electron field): key events would type into the button, and
    /// a space presses it. Nothing is clicked or typed.
    @Test func typeIntoAFieldWhileADialogKeepsFocusTypesNothing() {
        let (e, poster) = driveExecutor()
        let out = e.typeIntoElement("The report is ready.", pid: 42, mapping: nil, focus: { true }, axInsert: { nil },
                                    clickCenter: { Issue.record("no click"); return ExecOutcome(ok: true, via: "x") },
                                    fieldFocus: { .blocked })
        #expect(!out.ok && out.error == "stale_target")
        #expect(poster.log.isEmpty && e.postedCount == 0)
        // Focus with the field: the key fallback types.
        let typed = e.typeIntoElement("Jev", pid: 42, mapping: nil, focus: { true }, axInsert: { nil },
                                      clickCenter: { ExecOutcome(ok: true, via: "x") }, fieldFocus: { .inField })
        #expect(typed.ok && poster.log.contains { $0.0.kind == .unicode && $0.0.text == "Jev" })
    }

    /// Focus in another ordinary window of the app: one click at the field
    /// brings its window forward, then focus is checked again.
    @Test func focusInAnotherWindowClicksTheFieldOnceThenChecksAgain() {
        let (e, poster) = driveExecutor()
        var answers: [FocusGuard<AXContainer>.FieldFocus] = [.otherWindow, .inField]
        var clicks = 0
        let typed = e.typeIntoElement("Jev", pid: 42, mapping: nil, focus: { true }, axInsert: { nil },
                                      clickCenter: { clicks += 1; return ExecOutcome(ok: true, via: "x") },
                                      fieldFocus: { answers.removeFirst() })
        #expect(typed.ok && clicks == 1 && poster.log.contains { $0.0.kind == .unicode && $0.0.text == "Jev" })
        // Still elsewhere after the click: nothing typed, no second click.
        let (e2, poster2) = driveExecutor()
        clicks = 0
        let refused = e2.typeIntoElement("Jev", pid: 42, mapping: nil, focus: { true }, axInsert: { nil },
                                         clickCenter: { clicks += 1; return ExecOutcome(ok: true, via: "x") },
                                         fieldFocus: { .otherWindow })
        #expect(refused.error == "stale_target" && clicks == 1 && poster2.log.isEmpty)
    }

    /// AX insert posts no key events: where focus sits is not asked.
    @Test func axInsertIsNotChecked() {
        let e = Executor(mode: .background, targetApp: "FixtureApp", poster: RecordingPoster())
        let out = e.typeIntoElement("a b", pid: 42, mapping: nil, focus: { true },
                                    axInsert: { ExecOutcome(ok: true, via: "ax-insert") },
                                    clickCenter: { ExecOutcome(ok: true, via: "x") },
                                    fieldFocus: { Issue.record("not asked"); return .blocked })
        #expect(out.ok && out.via == "ax-insert")
    }
}
