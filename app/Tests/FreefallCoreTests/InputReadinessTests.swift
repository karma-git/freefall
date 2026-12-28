import Foundation
import Testing
@testable import FreefallCore

/// X, 16 Dec: an AI agent installed Freefall, and then it "does not take
/// input". The grants were on the agent's terminal, not on Freefall.app, and
/// the request went out with no frame to follow it. Each missing grant is now
/// named before the request, and says it is Freefall, not the terminal.
@Suite struct InputReadinessTests {
    typealias P = InputReadiness.Permissions
    let all = P(screenRecording: true, accessibility: true, microphone: .allowed)

    @Test func everythingAllowedStopsNothing() {
        #expect(InputReadiness.blocking(all, for: .typed) == nil)
        #expect(InputReadiness.blocking(all, for: .spoken) == nil)
    }

    @Test func screenRecordingOffStopsBothInputsAndNamesFreefallNotTheTerminal() {
        var p = all
        p.screenRecording = false
        for input in [InputReadiness.Input.typed, .spoken] {
            let problem = InputReadiness.blocking(p, for: input)
            #expect(problem?.id == "screen-recording")
            #expect(problem?.full.contains("Screen & System Audio Recording") == true)
            #expect(problem?.full.contains("turn on Freefall (not your terminal)") == true)
            #expect(problem?.full.contains("quit and reopen Freefall") == true)
        }
    }

    @Test func accessibilityOffStopsBothInputsWithThePageNameOfThisMacOS() {
        var p = all
        p.accessibility = false
        let old = InputReadiness.blocking(p, for: .typed, controlName: "Accessibility", page: "Accessibility")
        #expect(old?.id == "accessibility")
        #expect(old?.short == "Allow Accessibility for Freefall")
        #expect(old?.full.contains("Privacy & Security > Accessibility") == true)
        #expect(old?.full.contains("add this copy with +") == true)
        let new = InputReadiness.blocking(p, for: .spoken, controlName: ControlPermission.overrideName,
                                          page: ControlPermission.overrideName)
        #expect(new?.full.contains("Privacy & Security > System & App Protection Override") == true)
    }

    func v(_ major: Int, _ minor: Int) -> OperatingSystemVersion {
        OperatingSystemVersion(majorVersion: major, minorVersion: minor, patchVersion: 0)
    }

    /// Public #1582, #1595 (jb510): on macOS 27.0 to 27.2 there is no
    /// Privacy & Security > Accessibility row; the switch is under Device
    /// Control and Data Access, so that is where the full text sends you.
    @Test func accessibilityOffOnMacOS27BeforePoint3NamesDeviceControl() {
        var p = all
        p.accessibility = false
        for version in [v(27, 0), v(27, 2)] {
            let problem = InputReadiness.blocking(p, for: .typed, controlName: ControlPermission.name(version),
                                                  page: ControlPermission.page(version))
            #expect(problem?.short == "Allow Accessibility for Freefall")
            #expect(problem?.full == "Freefall cannot read or use other apps: Accessibility is off for Freefall, "
                + "so no screen is sent and nothing is clicked or typed. Open System Settings > Privacy & Security > "
                + "Device Control and Data Access, turn on Freefall (not your terminal). If it is already on, turn it "
                + "off and on again, or remove Freefall with - and add this copy with +.")
        }
    }

    @Test func accessibilityTextIsUnchangedOnOlderMacOSAnd27Point3AndLater() {
        var p = all
        p.accessibility = false
        for version in [v(14, 0), v(26, 6)] {
            let problem = InputReadiness.blocking(p, for: .spoken, controlName: ControlPermission.name(version),
                                                  page: ControlPermission.page(version))
            #expect(problem?.full.contains("Open System Settings > Privacy & Security > Accessibility, turn on") == true)
            #expect(problem?.full.contains("Device Control") == false)
        }
        for version in [v(27, 3), v(28, 0)] {
            let problem = InputReadiness.blocking(p, for: .typed, controlName: ControlPermission.name(version),
                                                  page: ControlPermission.page(version))
            #expect(problem?.short == "Allow Freefall in Protection Override")
            #expect(problem?.full.contains("System & App Protection Override is off for Freefall") == true)
            #expect(problem?.full.contains("Privacy & Security > System & App Protection Override, turn on") == true)
        }
    }

    @Test func shortTextsFitTheCompanionLabel() {
        let none = P(screenRecording: false, accessibility: false, microphone: .denied)
        let problems = InputReadiness.problems(none, for: .spoken, controlName: ControlPermission.overrideName)
            + [InputReadiness.microphone(.restricted)!]
        #expect(problems.count == 4)
        for problem in problems {
            #expect(problem.short.count <= CompanionNotice.limit, "\(problem.short)")
            #expect(CompanionNotice(short: problem.short, full: problem.full).short == problem.short)
        }
    }

    @Test func microphoneMattersOnlyWhenSpeaking() {
        var p = all
        p.microphone = .denied
        #expect(InputReadiness.blocking(p, for: .typed) == nil, "typing still works without the mic")
        let spoken = InputReadiness.blocking(p, for: .spoken)
        #expect(spoken?.id == "microphone")
        #expect(spoken?.full.contains("Privacy & Security > Microphone") == true)
        #expect(spoken?.full.contains("type your request instead") == true)
        p.microphone = .notAsked
        #expect(InputReadiness.blocking(p, for: .spoken) == nil, "starting the mic asks macOS")
        p.microphone = .restricted
        #expect(InputReadiness.blocking(p, for: .spoken)?.full.contains("restricted") == true)
    }

    @Test func theMicrophoneIsNamedFirstForSpeechSoTheUserFixesWhatTheyJustTried() {
        let p = P(screenRecording: false, accessibility: false, microphone: .denied)
        #expect(InputReadiness.problems(p, for: .spoken).map(\.id) == ["microphone", "screen-recording", "accessibility"])
        #expect(InputReadiness.problems(p, for: .typed).map(\.id) == ["screen-recording", "accessibility"])
    }

    @Test func statusFileHasNoKeysAndListsEveryProblemForDoctor() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("readiness-\(UUID().uuidString)")
        defer { try? FileManager.default.removeItem(at: dir) }
        let url = dir.appendingPathComponent("Freefall/readiness.json")
        let p = P(screenRecording: false, accessibility: true, microphone: .denied)
        let status = InputReadiness.Status(checkedAt: Date(timeIntervalSince1970: 0), appPath: "/Applications/Freefall.app",
                                           permissions: p, provider: "OpenAI", modelKey: "missing",
                                           talkShortcutProblem: "⌥Space is already used by another app.")
        InputReadiness.write(status, to: url)
        let data = try Data(contentsOf: url)
        let json = try #require(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        #expect(json["version"] as? Int == 1)
        #expect(json["checked_at"] as? String == "1970-01-01T00:00:00Z")
        #expect(json["app_path"] as? String == "/Applications/Freefall.app")
        #expect(json["screen_recording"] as? Bool == false)
        #expect(json["accessibility"] as? Bool == true)
        #expect(json["microphone"] as? String == "denied")
        #expect(json["model_key"] as? String == "missing")
        #expect(json["problems"] as? [String] == ["microphone", "screen-recording", "model-key", "talk-shortcut"])
        let attrs = try FileManager.default.attributesOfItem(atPath: url.path)
        #expect((attrs[.posixPermissions] as? NSNumber)?.intValue == 0o600)
        #expect(try JSONDecoder().decode(InputReadiness.Status.self, from: data) == status)
    }

    /// `CGPreflightScreenCaptureAccess()` can say no while capture works
    /// (right after a grant, after an update). A frame from the capture
    /// stream is the better evidence, so it alone never stops a request.
    @Test func aRecentCapturedFrameOverridesAPreflightFalseNegative() {
        var p = all
        p.screenRecording = false
        p.screenFramesSeen = true
        #expect(p.screenRecordingWorks)
        #expect(InputReadiness.blocking(p, for: .typed) == nil)
        #expect(InputReadiness.blocking(p, for: .spoken) == nil)
        p.screenFramesSeen = false
        #expect(InputReadiness.blocking(p, for: .typed)?.id == "screen-recording", "no frame and no grant: still named")
    }

    @Test func onlyAFrameFromTheLastFewSecondsCounts() {
        let now = Date(timeIntervalSince1970: 1_000)
        #expect(!InputReadiness.framesSeen(lastFrame: nil, now: now))
        #expect(InputReadiness.framesSeen(lastFrame: now, now: now))
        #expect(InputReadiness.framesSeen(lastFrame: now.addingTimeInterval(-InputReadiness.framesSeenWindow), now: now))
        #expect(!InputReadiness.framesSeen(lastFrame: now.addingTimeInterval(-InputReadiness.framesSeenWindow - 0.1), now: now))
        #expect(!InputReadiness.framesSeen(lastFrame: now.addingTimeInterval(1), now: now), "a clock step back proves nothing")
    }

    @Test func staleGrantNoteNamesTheSwitchesThatDoNotHold() {
        #expect(InputReadiness.staleGrantNote(all) == nil)
        var p = all
        p.screenRecording = false
        let screen = InputReadiness.staleGrantNote(p, page: "Accessibility")
        #expect(screen?.contains("In Screen Recording, select Freefall, remove it with -, add this copy with +") == true)
        #expect(screen?.contains("an older copy after an update or a rebuild") == true)
        p.screenFramesSeen = true
        #expect(InputReadiness.staleGrantNote(p, page: "Accessibility") == nil, "capture works: nothing to fix")
        p.accessibility = false
        let control = InputReadiness.staleGrantNote(p, page: ControlPermission.overrideName)
        #expect(control?.contains("In \(ControlPermission.overrideName), select Freefall") == true)
        p.screenFramesSeen = false
        #expect(InputReadiness.staleGrantNote(p, page: "Accessibility")?
            .contains("In Screen Recording and Accessibility") == true)
    }

    /// Public #1582, #1595: on macOS 27.0 to 27.2 Freefall is listed under
    /// Device Control and Data Access, so the note names that page.
    @Test func staleGrantNoteNamesDeviceControlOnMacOS27BeforePoint3() {
        var p = all
        p.accessibility = false
        let note = InputReadiness.staleGrantNote(p, page: ControlPermission.page(v(27, 2)))
        #expect(note?.contains("In Device Control and Data Access, select Freefall") == true)
        #expect(InputReadiness.staleGrantNote(p, page: ControlPermission.page(v(26, 6)))?
            .contains("In Accessibility, select Freefall") == true)
    }

    @Test func screenRecordingProblemSaysWhatToDoWhenTheSwitchIsAlreadyOn() {
        #expect(InputReadiness.screenRecording().full.contains("If it is already on, remove Freefall with - and add this copy with +.") == true)
    }

    @Test func statusFileRecordsAPreflightThatDisagreesWithCapture() throws {
        let p = P(screenRecording: false, accessibility: true, microphone: .allowed, screenFramesSeen: true)
        let status = InputReadiness.Status(checkedAt: Date(timeIntervalSince1970: 0), appPath: "/Applications/Freefall.app",
                                           permissions: p, provider: "OpenAI", modelKey: "saved", talkShortcutProblem: nil)
        let data = try JSONEncoder().encode(status)
        let json = try #require(try JSONSerialization.jsonObject(with: data) as? [String: Any])
        #expect(json["screen_recording"] as? Bool == false)
        #expect(json["screen_frames_seen"] as? Bool == true)
        #expect(json["problems"] as? [String] == [], "capture works, so doctor reports no Screen Recording problem")
    }

    @Test func statusPathIsInFreefallsApplicationSupport() {
        let home = URL(fileURLWithPath: "/Users/" + "someone")  // split: the export drops a file with a home path
        #expect(InputReadiness.statusURL(home: home).path == home.path + "/Library/Application Support/Freefall/readiness.json")
    }

    /// Drive and Live need Input Monitoring (public #2862, #2379); typed and
    /// spoken requests in Background, Guide or a dry run do not.
    @Test func inputMonitoringStopsOnlyDriveAndLive() {
        var p = all
        p.inputMonitoring = false
        for input in [InputReadiness.Input.typed, .spoken] {
            #expect(InputReadiness.blocking(p, for: input) == nil)
            let problem = InputReadiness.blocking(p, for: input, driveOrLive: true)
            #expect(problem?.id == "input-monitoring")
            #expect(problem?.full.hasPrefix(InputReadiness.driveNeedsInputMonitoring) == true)
            #expect(problem?.full.contains("Privacy & Security > Input Monitoring") == true)
            #expect(problem?.full.contains("turn on Freefall (not your terminal)") == true)
            #expect(problem.map { $0.short.count <= 40 } == true)
        }
        #expect(InputReadiness.blocking(all, for: .typed, driveOrLive: true) == nil)
        // More basic grants come first.
        p.accessibility = false
        #expect(InputReadiness.problems(p, for: .typed, driveOrLive: true).map(\.id) == ["accessibility", "input-monitoring"])
        // The status file for `freefall-client doctor` is unchanged: it never lists it.
        #expect(!InputReadiness.problems(p, for: .spoken).map(\.id).contains("input-monitoring"))
    }
}
