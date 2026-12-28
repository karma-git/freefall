import Testing
@testable import FreefallCore

/// Drive is the default, but only after the user's own yes; a picked mode is kept.

@Test func aPickedModeIsKept() {
    for m in InputMode.allCases {
        #expect(DriveDefault.startMode(stored: m.rawValue, chosen: true, driveConsent: true) == m)
        #expect(DriveDefault.startMode(stored: m.rawValue, chosen: true, driveConsent: false) == m)
    }
    // A Background user from before the flag: the saved mode counts as picked.
    let chosen = DriveDefault.chosen(flag: nil, storedMode: "background")
    #expect(chosen)
    #expect(DriveDefault.startMode(stored: "background", chosen: chosen, driveConsent: true) == .background)
}

@Test func neverPickedRunsDriveOnlyOnceItIsAllowed() {
    #expect(!DriveDefault.chosen(flag: nil, storedMode: nil))
    #expect(!DriveDefault.chosen(flag: nil, storedMode: "nonsense"))
    #expect(DriveDefault.startMode(stored: nil, chosen: false, driveConsent: true) == .drive)
    #expect(DriveDefault.startMode(stored: nil, chosen: false, driveConsent: false) == .background)
    // The saved flag wins over a mode saved by code (turning Drive consent off saves Background).
    #expect(!DriveDefault.chosen(flag: false, storedMode: "background"))
    #expect(DriveDefault.startMode(stored: "background", chosen: false, driveConsent: true) == .drive)
}

@Test func theDriveStepIsOfferedOnceAndNeverToSomeoneWhoAllowedOrPicked() {
    #expect(DriveDefault.offersStep(chosen: false, driveConsent: false, shown: false))
    #expect(!DriveDefault.offersStep(chosen: false, driveConsent: false, shown: true))
    #expect(!DriveDefault.offersStep(chosen: false, driveConsent: true, shown: false))
    #expect(!DriveDefault.offersStep(chosen: true, driveConsent: false, shown: false))
}

@Test func theStepReadsInOneLook() {
    #expect(DriveDefault.lines.count <= 4)
    for line in DriveDefault.lines + [DriveDefault.title, DriveDefault.switchHint] {
        #expect(line.count <= 70, "\(line)")
    }
    let all = DriveDefault.lines.joined(separator: " ")
    for words in ["real mouse and keyboard", "Stop", "Esc twice to stop", "touch the mouse or keyboard to pause"] {
        #expect(all.contains(words), "\(words)")
    }
}
