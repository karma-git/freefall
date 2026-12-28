import Foundation
import Testing
@testable import FreefallApp
@testable import FreefallCore

/// Drive is the default: a picked mode is kept, a user who never picked one
/// gets the one-time Drive step, and only "Use Drive" allows Drive. Input
/// Monitoring is a seam here: no system prompt.
@MainActor
@Suite(.serialized) struct DriveDefaultAppTests {
    func store(_ suite: String, _ values: [String: Any] = [:]) -> UserDefaults {
        let d = UserDefaults(suiteName: suite)!
        d.removePersistentDomain(forName: suite)
        for (k, v) in values { d.set(v, forKey: k) }
        return d
    }

    func state(_ d: UserDefaults) -> (AppState, () -> Int) {
        let s = AppState(store: d)
        var asked = 0
        s.requestInputMonitoring = { asked += 1 }
        return (s, { asked })
    }

    @Test func aNewInstallStartsInBackgroundAndGetsTheStep() {
        let (s, asked) = state(store("ai.freefall.drive-default.new"))
        #expect(s.mode == .background)
        #expect(!s.driveConsent && !s.modeChosen)
        #expect(s.offersDriveStep)
        #expect(asked() == 0)
    }

    @Test func useDriveAllowsDriveAsksForInputMonitoringAndSticks() {
        let d = store("ai.freefall.drive-default.use")
        let (s, asked) = state(d)
        s.answerDriveStep(useDrive: true)
        #expect(s.driveConsent && s.mode == .drive && s.modeChosen)
        #expect(asked() == 1)
        #expect(!s.offersDriveStep)
        let (again, _) = state(d)
        #expect(again.mode == .drive && again.driveConsent && !again.offersDriveStep)
    }

    @Test func useBackgroundGivesNoConsentAndSticks() {
        let d = store("ai.freefall.drive-default.bg")
        let (s, asked) = state(d)
        s.answerDriveStep(useDrive: false)
        #expect(!s.driveConsent && s.mode == .background && s.modeChosen)
        #expect(asked() == 0)
        let (again, _) = state(d)
        #expect(again.mode == .background && !again.driveConsent && !again.offersDriveStep)
    }

    @Test func closingTheStepKeepsBackgroundAndDoesNotAskAgain() {
        let d = store("ai.freefall.drive-default.closed")
        let (s, asked) = state(d)
        #expect(s.driveStepClosed())
        #expect(!s.driveConsent && s.mode == .background && !s.modeChosen)
        #expect(!s.driveStepClosed())  // a second close, or a close after an answer, does nothing
        #expect(asked() == 0)
        let (again, _) = state(d)
        #expect(!again.offersDriveStep && again.mode == .background)
    }

    @Test func anExistingBackgroundPickIsKept() {
        // Before the chosen flag the mode was saved only when the user changed it.
        let d = store("ai.freefall.drive-default.legacy-bg", ["mode": "background", "driveConsent": true, "onboarded": true])
        let (s, _) = state(d)
        #expect(s.modeChosen && s.mode == .background && !s.offersDriveStep)
    }

    @Test func anExistingNeverPickedUserWithConsentGetsDriveWithNoStep() {
        let d = store("ai.freefall.drive-default.legacy-consent", ["driveConsent": true, "onboarded": true])
        let (s, _) = state(d)
        #expect(!s.modeChosen && s.mode == .drive && !s.offersDriveStep)
    }

    @Test func anExistingNeverPickedUserWithoutConsentGetsTheStepOnce() {
        let d = store("ai.freefall.drive-default.legacy-none", ["onboarded": true])
        let (s, _) = state(d)
        #expect(s.mode == .background && s.offersDriveStep)
        s.driveStepClosed()
        let (again, _) = state(d)
        #expect(!again.offersDriveStep)
    }

    @Test func turningDriveConsentOffIsNotAPickAndEndsTheStep() {
        let d = store("ai.freefall.drive-default.consent-off", ["driveConsent": true])
        let (s, _) = state(d)
        #expect(s.mode == .drive)
        s.driveConsent = false
        #expect(s.mode == .background && !s.modeChosen && !s.offersDriveStep)
        // Allowing Drive again later, with no pick, gives Drive now and at the next start.
        s.driveConsent = true
        #expect(s.mode == .drive && !s.modeChosen)
        let (again, _) = state(d)
        #expect(again.mode == .drive && !again.modeChosen)
    }

    @Test func allowingDriveInSettingsKeepsAPickedMode() {
        let d = store("ai.freefall.drive-default.allow-picked", ["mode": "guide"])
        let (s, _) = state(d)
        s.driveConsent = true
        #expect(s.mode == .guide && s.modeChosen)
    }

    @Test func theStepConnectsOnceAndNeverOverASessionBeingOpened() {
        let (s, _) = state(store("ai.freefall.drive-default.connect"))
        #expect(s.connectsAfterDriveStep)
        s.status = .connecting
        #expect(!s.connectsAfterDriveStep)
    }

    @Test func aPickerChangeIsAPick() {
        let d = store("ai.freefall.drive-default.picker", ["driveConsent": true])
        let (s, _) = state(d)
        s.modePick.wrappedValue = .guide
        #expect(s.modeChosen && s.mode == .guide)
        let (again, _) = state(d)
        #expect(again.mode == .guide)
    }
}
