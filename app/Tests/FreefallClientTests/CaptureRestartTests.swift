import Foundation
import Testing
@testable import FreefallClient
import FreefallCore
import ScreenCaptureKit

/// The system stops a running capture when its display sleeps or is replaced.
/// No screen capture or permission prompt here: only the session's response.
@MainActor
@Suite struct CaptureRestartTests {
    @Test func restartDelayDoublesUpToThirtySeconds() {
        #expect((0...6).map { ClientSession.captureRestartDelay(after: $0) } == [1, 2, 4, 8, 16, 30, 30])
    }

    @Test func restartsTheCurrentCaptureOnceAfterASystemStop() {
        let session = ClientSession(config: SessionConfig())
        let old = session.newCapturer()
        let current = session.newCapturer()
        session.capturer = current
        var logs: [String] = []
        session.events.log = { logs.append($0.text) }

        session.captureStopped(old)  // a capturer already replaced
        #expect(session.captureRestart == nil)

        session.captureStopped(current)
        session.captureStopped(current)  // a second report while one restart waits
        #expect(session.captureRestart != nil && session.captureRestarts == 1)
        #expect(logs == ["capture: stopped by the system; restarting in 1 s"])

        session.close()
        #expect(session.captureRestart == nil)
        session.captureStopped(current)
        #expect(session.captureRestart == nil && logs.count == 1)
    }

    /// A start that fails while restarting: SCStreamErrorDomain, as for a display that is not there.
    static let gone = NSError(domain: "SCStreamErrorDomain", code: -3815)

    @Test func aFailedRestartIsTriedAgainAndReportedOnlyAfterAboutAMinute() {
        let session = ClientSession(config: SessionConfig())
        let c = session.newCapturer()
        session.capturer = c
        session.captureRestarts = 1  // the system stopped capture and it restarted once
        var logs: [String] = []
        var errors: [String] = []
        session.events.log = { logs.append($0.text) }
        session.events.error = { errors.append($0.code) }

        session.captureStartFailed(c, error: Self.gone, permitted: true)
        #expect(session.captureRestart != nil && session.captureRestarts == 2)
        #expect(logs.last == "capture: restart failed; restarting in 2 s" && errors.isEmpty)

        session.captureRestarts = 6  // about a minute of tries
        session.captureStartFailed(c, error: Self.gone, permitted: true)
        #expect(session.captureRestart != nil && errors == ["capture_start"])
        session.close()
    }

    @Test func whileTheDisplaysSleepARestartWaitsForThemToWake() {
        let session = ClientSession(config: SessionConfig())
        let c = session.newCapturer()
        session.capturer = c
        session.captureRestarts = 1
        session.screensAsleep = true
        var logs: [String] = []
        session.events.log = { logs.append($0.text) }

        session.captureStartFailed(c, error: Self.gone, permitted: true)
        #expect(session.captureRestart == nil && !session.capturing)
        #expect(logs.last == "capture: waiting for the displays to wake")

        session.screensWoke()
        #expect(!session.screensAsleep && session.captureRestart != nil)
        #expect(logs.last == "capture: the displays woke; restarting in 1 s")
        session.close()
    }

    /// Locking the Mac (#2351): a restart while locked waits, and unlocking
    /// restarts within a second. The lock observers go with the session.
    @Test func unlockingRestartsACaptureThatFailedWhileLocked() {
        let session = ClientSession(config: SessionConfig())
        let c = session.newCapturer()
        session.capturer = c
        session.watchScreens()
        #expect(session.lockObservers.count == 2)
        session.captureRestarts = 1
        session.screensAsleep = true  // what com.apple.screenIsLocked sets
        var logs: [String] = []
        session.events.log = { logs.append($0.text) }

        session.captureStartFailed(c, error: Self.gone, permitted: true)
        #expect(session.captureRestart == nil)
        #expect(logs.last == "capture: waiting for the displays to wake")

        session.screensWoke(why: "capture: the screen was unlocked")
        #expect(!session.screensAsleep && session.captureRestart != nil)
        #expect(logs.last == "capture: the screen was unlocked; restarting in 1 s")
        session.close()
        #expect(session.lockObservers.isEmpty && session.screenObservers.isEmpty)
    }

    @Test func wakingDisplaysLeaveARunningCaptureAlone() {
        let session = ClientSession(config: SessionConfig())
        session.capturer = session.newCapturer()
        session.capturing = true
        session.screensWoke()  // no system stop since the last frame
        #expect(session.captureRestart == nil && session.captureRestarts == 0)
    }

    @Test func aRestartWithoutPermissionIsReportedNotRetried() {
        let session = ClientSession(config: SessionConfig())
        let c = session.newCapturer()
        session.capturer = c
        session.captureRestarts = 1
        var errors: [String] = []
        session.events.error = { errors.append($0.code) }
        session.captureStartFailed(c, error: Self.gone, permitted: false)
        #expect(session.captureRestart == nil && errors == ["capture_start"])
    }

    /// Stop and Escape pause input, not capture: a capture the system stops
    /// during the pause restarts, so the user resumes onto the current screen.
    @Test func aPauseDoesNotHoldBackARestart() {
        let session = ClientSession(config: SessionConfig())
        let c = session.newCapturer()
        session.capturer = c
        var logs: [String] = []
        session.events.log = { logs.append($0.text) }

        session.captureStopped(c)
        session.userStop()  // a restart waits when the user pauses
        #expect(session.stopped && session.captureRestart != nil && session.restartsCapture(c))

        session.captureStartFailed(c, error: Self.gone, permitted: true)  // it ran, during the pause, and failed
        #expect(session.captureRestart != nil && session.captureRestarts == 2)
        #expect(logs.last == "capture: restart failed; restarting in 2 s")

        session.captureRestart?.cancel()
        session.captureRestart = nil
        session.captureStopped(c)  // the system stops capture again, still paused
        #expect(session.captureRestart != nil && session.captureRestarts == 3)
        session.close()
    }

    @Test func aClosedSessionOrAReplacedCaptureIsNotRestarted() {
        let session = ClientSession(config: SessionConfig())
        let c = session.newCapturer()
        session.capturer = c
        session.capturer = session.newCapturer()
        #expect(!session.restartsCapture(c))

        session.capturer = c
        session.captureRestarts = 1
        session.close()
        #expect(!session.restartsCapture(c))
        session.scheduleCaptureRestart(of: c, why: "capture: the displays woke")
        session.screensWoke()
        #expect(session.captureRestart == nil && session.captureRestarts == 1)
    }

    /// A last picture of the stopped stream (a snapshot, or a frame already on
    /// its way) can arrive while the restart waits. Counting it as a recovery
    /// made the restart, when it failed, look like a first start: reported at
    /// once and never tried again.
    @Test func aLateFrameOfTheStoppedStreamIsNotARecovery() {
        let session = ClientSession(config: SessionConfig())
        let c = session.newCapturer()
        session.capturer = c
        var errors: [String] = []
        session.events.error = { errors.append($0.code) }

        session.captureStopped(c)
        session.captureRecovered()
        #expect(session.captureRestarts == 1)

        session.cancelCaptureRestart()  // the restart ran, and failed
        session.captureStartFailed(c, error: Self.gone, permitted: true)
        #expect(session.captureRestart != nil && session.captureRestarts == 2 && errors.isEmpty)

        session.cancelCaptureRestart()  // the next one ran, and a frame came
        session.captureRecovered()
        #expect(session.captureRestarts == 0)
        session.close()
    }

    @Test func ownStopIsNotRestarted() {
        let session = ClientSession(config: SessionConfig())
        let c = session.newCapturer()
        session.capturer = c
        c.stop()
        session.captureStopped(c)
        #expect(session.captureRestart == nil && session.captureRestarts == 0)
        #expect(!session.restartsCapture(c))  // nor by a restart already waiting
    }

    /// What ScreenCaptureKit reports when the user stops sharing from the menu bar.
    static let userStopped = NSError(domain: SCStreamError.errorDomain, code: SCStreamError.Code.userStopped.rawValue)

    /// The user stops sharing: the session's sharing ends, with no restart.
    /// Sleep, lock and unlock afterwards must not start capture again, even
    /// with an earlier system stop still counted and a restart waiting.
    @Test func afterTheUserStopsSharingSleepLockAndUnlockDoNotRestartCapture() {
        let session = ClientSession(config: SessionConfig())
        let c = session.newCapturer()
        session.capturer = c
        session.capturing = true
        session.watchScreens()
        var logs: [String] = []
        var errors: [String] = []
        session.events.log = { logs.append($0.text) }
        session.events.error = { errors.append($0.code) }

        session.captureStopped(c)  // an earlier system stop: a restart waits
        #expect(session.captureRestart != nil && session.captureRestarts == 1)

        session.captureStopped(c, error: Self.userStopped)
        #expect(session.sharingStoppedByUser && c.stopped && session.stopped)
        #expect(session.captureRestart == nil && !session.restartsCapture(c))
        #expect(errors == ["capture_stopped"])
        #expect(logs.contains("capture: stopped by the user; not restarting"))

        session.screensAsleep = true  // the Mac sleeps (screensDidSleep)
        session.screensWoke()  // it wakes
        session.screensAsleep = true  // it locks (com.apple.screenIsLocked)
        session.screensWoke(why: "capture: the screen was unlocked")  // it unlocks
        session.captureStartFailed(c, error: Self.gone, permitted: true)  // a late report of a failed start
        session.scheduleCaptureRestart(of: c, why: "capture: the displays woke")
        session.captureStopped(c, error: Self.userStopped)  // reported twice
        session.startCapture()

        #expect(session.captureRestart == nil && session.captureRestarts == 1)
        #expect(session.capturer === c && c.stopped)
        #expect(!logs.contains { $0.contains("restarting in") && $0 != "capture: stopped by the system; restarting in 1 s" })
        #expect(errors.filter { $0 == "capture_stopped" }.count == 1)
        session.close()
    }

    /// Any other stop the stream reports is the system's: it still restarts.
    @Test func aStreamStopThatIsNotTheUsersStillRestarts() {
        let session = ClientSession(config: SessionConfig())
        let c = session.newCapturer()
        session.capturer = c
        let system = NSError(domain: SCStreamError.errorDomain, code: SCStreamError.Code.noCaptureSource.rawValue)
        session.captureStopped(c, error: system)
        #expect(!session.sharingStoppedByUser && session.captureRestart != nil && session.captureRestarts == 1)
        session.close()
    }
}
