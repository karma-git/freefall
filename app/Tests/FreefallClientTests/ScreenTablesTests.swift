import AppKit
import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// The app a whole-screen table is read from, as the session sees it (name,
/// pid, bundle). A fixture, not this test process: a test process that
/// LaunchServices has not registered yet (seen under load) has no name and
/// pid -1, so a test built on NSRunningApplication.current failed on the
/// machine, not on the code.
private final class FixtureApp: NSRunningApplication {
    static let name = "Fixture App 7f3c"
    override var localizedName: String? { Self.name }
    override var processIdentifier: pid_t { 4242 }
    override var bundleIdentifier: String? { "ai.freefall.fixture-7f3c" }
    override var bundleURL: URL? { nil }
}

/// Element tables with the whole screen shared and no target app: one app's
/// table, the app commands go to. Offline: no capture, no posted events.
@Suite struct ScreenTablesTests {
    @Test func backgroundTablesFollowTheAppCommandsWentTo() {
        let e = Executor(mode: .background)
        var running: Set<pid_t> = [77]
        e.frontmostPID = { 42 }
        e.isRunning = { running.contains($0) }
        #expect(e.elementApp() == 42)  // nothing ran yet: the app in front
        e.lastPID = 77
        #expect(e.elementApp() == 77)  // the app the last command went to
        running = []
        #expect(e.elementApp() == 42)  // it quit: the app in front again
        e.lastPID = e.ownPID
        #expect(e.elementApp() == 42)  // never Freefall
        e.frontmostPID = { e.ownPID }
        #expect(e.elementApp() == nil)  // Freefall in front, nothing else: no app
    }

    @Test func driveTablesAreTheAppInFront() {
        let e = Executor(mode: .drive)
        e.isRunning = { _ in true }
        e.lastPID = 77
        e.frontmostPID = { 42 }
        #expect(e.elementApp() == 42)
        e.frontmostPID = { e.ownPID }
        #expect(e.elementApp() == nil)
    }

    @Test func aTargetAppKeepsItsOwnTable() {
        let e = Executor(mode: .background, targetApp: "No Such App 7f3c")
        e.frontmostPID = { 42 }
        e.isRunning = { _ in true }
        e.lastPID = 77
        #expect(e.elementApp() == nil)  // only the target app, by name; it is not running
    }

    @Test func aClickAtAnElementCoveredByAnotherAppIsRefused() {
        let p = CGPoint(x: 10, y: 10)
        #expect(Executor.covered(at: p, pid: 5, hasTarget: false, top: { _ in 9 }))
        #expect(!Executor.covered(at: p, pid: 5, hasTarget: false, top: { _ in 5 }))
        #expect(!Executor.covered(at: p, pid: 5, hasTarget: false, top: { _ in nil }))
        #expect(!Executor.covered(at: p, pid: 5, hasTarget: true, top: { _ in 9 }))  // a target app: checks as before
        #expect(Executor.coveredByWindow.hasPrefix("covered_by_window: "))
        #expect(!Executor.coveredByWindow.contains("Notes"))  // the other app is never named
    }

    @Test func onlyAWholeScreenSessionWithNoTargetReadsTheScreenApp() {
        var cfg = SessionConfig()
        cfg.captureEnabled = false
        cfg.captureMode = .screen
        cfg.targetApp = nil
        #expect(ClientSession(config: cfg).screenTables)
        cfg.targetApp = "FixtureApp"
        #expect(!ClientSession(config: cfg).screenTables)  // the target app's table, as before
        cfg.captureMode = .app
        #expect(!ClientSession(config: cfg).screenTables)  // Private mode: never another app
    }

    @Test func aWholeScreenReadUsesTheExecutorsApp() async {
        var cfg = SessionConfig()
        cfg.captureEnabled = false
        cfg.captureMode = .screen
        cfg.mode = .background
        let s = ClientSession(config: cfg)
        let me: NSRunningApplication = FixtureApp()
        s.screenTableApp = { me }
        let pid = me.processIdentifier
        // Another app's window over the top-left corner.
        s.screenWindows = { [ScreenTableFilter.Window(pid: pid + 1, rect: CGRect(x: 0, y: 0, width: 50, height: 50))] }
        let read = Locked<(pid: pid_t?, kept: [Bool])?>(nil)
        s.readTable = { app, _, keep in
            func at(_ x: Double, _ layer: String? = nil) -> Bool {
                keep?(ElementSnapshot(role: "AXButton", name: "x", frame: [x, x, 10, 10], enabled: true, pid: pid),
                      AXElementInfo(role: "AXButton", title: "x", x: 0, y: 0, w: 10, h: 10, layer: layer)) ?? true
            }
            read.set((app?.processIdentifier, [at(10), at(100), at(10, "menu")]))
            return ([], false)
        }
        let m = Mapping(shotW: 128, shotH: 96, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 64, heightPt: 48, scale: 2))
        s.refreshElements(seq: 1, mapping: m)
        for _ in 0..<100 where read.get() == nil { try? await Task.sleep(nanoseconds: 10_000_000) }
        #expect(read.get()?.pid == pid)
        // Covered: dropped. On no window: kept. In an open menu: kept.
        #expect(read.get()?.kept == [false, true, true])
    }

    /// A whole-screen session reading the fixture app's table, with one
    /// element under another app's window ("Secret note") and one in view.
    /// Returns what goes out.
    @MainActor
    func publishedTable(task: TaskUpdated?) async throws -> (titles: [String], covered: [Int]?) {
        let t = try await published(task: task)
        return (t.infos.compactMap(\.title), t.covered)
    }

    /// The same session, with `rows` (role, title, value, top-left) read
    /// for the fixture app; everything that goes out.
    @MainActor
    func published(task: TaskUpdated?,
                   rows: [(String, String, String?, Double)] = [("AXButton", "Secret note", nil, 10), ("AXButton", "Visible", nil, 100)],
                   coveredText: Bool = true, bundle: String? = nil, showing: PasswordManagers.Showing = .init())
        async throws -> (infos: [AXElementInfo], covered: [Int]?)
    {
        var cfg = SessionConfig()
        cfg.captureEnabled = false
        cfg.captureMode = .screen
        cfg.mode = .background
        let s = ClientSession(config: cfg)
        let me: NSRunningApplication = FixtureApp()
        let pid = me.processIdentifier
        s.screenTableApp = { me }
        s.coveredTextAllowed = { coveredText }
        s.tableSourceShowing = { _ in showing }
        if let bundle { s.tableSourceBundle = { _ in bundle } }
        if let task { s.noteTask(task) }
        s.screenWindows = { [ScreenTableFilter.Window(pid: pid + 1, rect: CGRect(x: 0, y: 0, width: 50, height: 50))] }
        s.readTable = { app, _, keep in
            // ElementReader.table with synthetic elements: `keep` drops
            // before numbering, as there; no app, no rows, as there.
            guard app != nil else { return ([], false) }
            let entries = rows.map { role, title, value, at in
                // A text field row with every text attribute set, as a reader that forgot the rule would give it.
                let all = role == "AXButton" ? nil : title
                return ElementEntry(info: AXElementInfo(role: role, title: title, label: all, placeholder: all, id: all, value: value,
                                                        x: 0, y: 0, w: 10, h: 10, help: all, ancestor: all, dialog: all),
                             actionable: true,
                             snapshot: ElementSnapshot(role: role, name: title, frame: [at, at, 10, 10], enabled: true, pid: pid),
                             ref: AXNode.application(pid: 1))
            }
            let (numbered, cut) = ElementOrdering.numbered(entries.filter { keep?($0.snapshot, $0.info) ?? true })
            return (numbered, cut)
        }
        var out: (infos: [AXElementInfo], covered: [Int]?)?
        s.tablePublished = { infos, _, covered in out = (infos, covered) }
        let m = Mapping(shotW: 128, shotH: 96, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 64, heightPt: 48, scale: 2))
        s.refreshElements(seq: 1, mapping: m)
        for _ in 0..<200 where out == nil { try await Task.sleep(nanoseconds: 10_000_000) }
        return try #require(out)
    }

    @MainActor @Test func noTextFromACoveredWindowOfAnotherAppIsSent() async throws {
        // No task, or a task that names another app: not the target app.
        for task in [nil, TaskUpdated(taskID: "1", state: "active", title: "add 2 and 2 in Calculator", origin: "user")] {
            let t = try await publishedTable(task: task)
            #expect(t.titles == ["Visible"] && t.covered == nil)
        }
        // A model-added task's words name no app.
        let name = FixtureApp.name
        let model = try await publishedTable(task: TaskUpdated(taskID: "2", state: "active", title: "use \(name)", origin: "model"))
        #expect(model.titles == ["Visible"] && model.covered == nil)
    }

    @MainActor @Test func passwordFieldsCarryNoTextCoveredOrInView() async throws {
        // The target app, so its covered rows are listed too: a password
        // field under another window and one in view, both given every text
        // attribute, go out as role and frame only. Another app's covered
        // password field is not listed at all.
        let name = FixtureApp.name
        let rows: [(String, String, String?, Double)] = [
            ("AXSecureTextField", "Bank password", "hunter2", 10), ("AXSecureTextField", "PIN", "4321", 100),
            ("AXButton", "Visible", nil, 120),
        ]
        let target = try await published(task: TaskUpdated(taskID: "4", state: "active", title: "sign in to \(name)",
                                                            origin: "user"), rows: rows)
        let secure = target.infos.filter { $0.role == "AXSecureTextField" }
        #expect(secure.count == 2 && target.covered?.count == 1)
        for e in secure {
            #expect(e == ElementContext.textFree(e))
            #expect([e.title, e.label, e.placeholder, e.id, e.value, e.help, e.ancestor, e.dialog].allSatisfy { $0 == nil })
        }
        let other = try await published(task: nil, rows: rows)
        #expect(other.infos.map(\.role) == ["AXSecureTextField", "AXButton"] && other.covered == nil)
        #expect(other.infos.allSatisfy { $0.role != "AXSecureTextField" || ($0.title == nil && $0.value == nil) })
    }

    /// Until the user accepts the disclosure that names covered-window text
    /// (an acceptance of the older text), even the task's target app lists
    /// only what is in view, as before.
    @MainActor @Test func noCoveredTextBeforeTheWiderDisclosureIsAccepted() async throws {
        let name = FixtureApp.name
        let task = TaskUpdated(taskID: "5", state: "active", title: "tidy up in \(name) please", origin: "user")
        let before = try await published(task: task, coveredText: false)
        #expect(before.infos.compactMap(\.title) == ["Visible"] && before.covered == nil)
        let after = try await published(task: task, coveredText: true)
        #expect(Set(after.infos.compactMap(\.title)) == ["Secret note", "Visible"] && after.covered?.count == 1)
    }

    /// System Settings with its Passwords pane open gives no table at all, by
    /// pane identity (its extension's identifier, in any language) or its
    /// window title, whatever the hide-password-managers setting; and the
    /// app in front while Secure Input is on gives none either.
    @MainActor @Test func aPasswordsPaneOrSecureInputGivesNoTable() async throws {
        let rows: [(String, String, String?, Double)] = [("AXStaticText", "example.com", nil, 100), ("AXButton", "jane@example.com", nil, 120)]
        let settings = "com.apple.systempreferences"
        let pane = PasswordManagers.Showing(windowTitles: ["Mots de passe"], identifiers: ["com.apple.Passwords-Settings.extension"])
        #expect(try await published(task: nil, rows: rows, bundle: settings, showing: pane).infos.isEmpty)
        let titled = PasswordManagers.Showing(windowTitles: ["Passwords"])
        #expect(try await published(task: nil, rows: rows, bundle: settings, showing: titled).infos.isEmpty)
        let secure = PasswordManagers.Showing(secureInput: true, front: true)
        #expect(try await published(task: nil, rows: rows, showing: secure).infos.isEmpty)
        // Another pane, or Secure Input held by another app: the table as before.
        let general = PasswordManagers.Showing(windowTitles: ["General"], identifiers: ["com.apple.Settings.PrivacySecurity"])
        #expect(try await published(task: nil, rows: rows, bundle: settings, showing: general).infos.count == 2)
        #expect(try await published(task: nil, rows: rows, showing: .init(secureInput: true, front: false)).infos.count == 2)
    }

    @MainActor @Test func theTaskTargetAppListsItsCoveredElementsMarked() async throws {
        let name = FixtureApp.name
        let t = try await publishedTable(task: TaskUpdated(taskID: "3", state: "active", title: "tidy up in \(name) please",
                                                          origin: "user"))
        #expect(Set(t.titles) == ["Secret note", "Visible"])
        let n = try #require(t.covered)
        #expect(n.count == 1)
    }

    @Test func theTargetAppIsTheOneTheUserNamedOrAnOpenOpened() {
        let opened: Set<String> = ["/Applications/Safari.app"]
        #expect(ClientSession.isTaskTarget(appName: "Notes", bundlePath: nil, taskTitle: "write a note in notes", opened: []))
        #expect(ClientSession.isTaskTarget(appName: "System Settings", bundlePath: nil, taskTitle: "open System Settings, then Wi-Fi",
                                           opened: []))
        #expect(!ClientSession.isTaskTarget(appName: "Notes", bundlePath: nil, taskTitle: "write footnotes", opened: []))  // whole words
        #expect(!ClientSession.isTaskTarget(appName: "Mail", bundlePath: nil, taskTitle: nil, opened: []))
        #expect(ClientSession.isTaskTarget(appName: "Safari", bundlePath: "/Applications/Safari.app", taskTitle: nil, opened: opened))
        #expect(!ClientSession.isTaskTarget(appName: "", bundlePath: nil, taskTitle: "anything", opened: []))
    }

    @Test func aNewTaskForgetsTheAppsOpenedForTheLastOne() {
        var cfg = SessionConfig()
        cfg.captureEnabled = false
        let s = ClientSession(config: cfg)
        s.noteTask(TaskUpdated(taskID: "1", state: "active", title: "open Safari", origin: "user"))
        s.executor.noteOpened("/Applications/Safari.app")
        s.noteTask(TaskUpdated(taskID: "1", state: "active", title: "open Safari", origin: "user"))  // the same task again
        #expect(s.executor.openedApps == ["/Applications/Safari.app"])
        s.noteTask(TaskUpdated(taskID: "1", state: "done", title: "open Safari", origin: "user"))
        #expect(s.executor.openedApps.isEmpty && s.userTaskTitle == nil)
    }

    @Test func coveredElementsAreFilteredByTheWindowOnTop() {
        let snap = ElementSnapshot(role: "AXButton", name: "Send", frame: [10, 10, 20, 20], enabled: true, pid: 5)
        let mine = ScreenTableFilter.Window(pid: 5, rect: CGRect(x: 0, y: 0, width: 100, height: 100))
        let other = ScreenTableFilter.Window(pid: 9, rect: CGRect(x: 0, y: 0, width: 40, height: 40))
        #expect(ScreenTableFilter.uncovered(snap, layer: nil, pid: 5, windows: [mine, other]))  // its own window is on top
        #expect(!ScreenTableFilter.uncovered(snap, layer: nil, pid: 5, windows: [other, mine]))  // another app's is
        #expect(ScreenTableFilter.uncovered(snap, layer: "popover", pid: 5, windows: [other, mine]))
        #expect(!ScreenTableFilter.uncovered(snap, layer: "dialog", pid: 5, windows: [other, mine]))  // a normal window
        #expect(ScreenTableFilter.uncovered(snap, layer: nil, pid: 5, windows: []))
    }

    @Test func aWindowAboveNormalLevelCoversEvenAnOpenMenu() {
        // A system prompt (a modal panel, level 8) or a floating panel of
        // another app is over the element: a click there lands on it.
        let snap = ElementSnapshot(role: "AXButton", name: "Bold", frame: [10, 10, 20, 20], enabled: true, pid: 5)
        let mine = ScreenTableFilter.Window(pid: 5, rect: CGRect(x: 0, y: 0, width: 100, height: 100))
        let prompt = ScreenTableFilter.Window(pid: 9, rect: CGRect(x: 0, y: 0, width: 40, height: 40), layer: 8)
        #expect(!ScreenTableFilter.uncovered(snap, layer: nil, pid: 5, windows: [prompt, mine]))
        #expect(!ScreenTableFilter.uncovered(snap, layer: "menu", pid: 5, windows: [prompt, mine]))
        #expect(!ScreenTableFilter.uncovered(snap, layer: "popover", pid: 5, windows: [prompt, mine]))
        let ownMenu = ScreenTableFilter.Window(pid: 5, rect: CGRect(x: 0, y: 0, width: 40, height: 40), layer: 101)
        #expect(ScreenTableFilter.uncovered(snap, layer: "menu", pid: 5, windows: [ownMenu, prompt, mine]))
        // No centre: unknown, so covered (never named).
        let noFrame = ElementSnapshot(role: "AXMenuItem", name: "Copy", frame: [], enabled: true, pid: 5)
        #expect(!ScreenTableFilter.uncovered(noFrame, layer: "menu", pid: 5, windows: []))
    }

    @Test func aRowHalfUnderAPromptIsCoveredAsAWhole() {
        // A wide row whose centre is on its own window and whose right half
        // is under a permission prompt: a click on the prompt part must not
        // be named by the row, so the whole row is covered (press by number).
        let row = ElementSnapshot(role: "AXRow", name: "Inbox item", frame: [0, 100, 400, 20], enabled: true, pid: 5)
        let mine = ScreenTableFilter.Window(pid: 5, rect: CGRect(x: 0, y: 0, width: 800, height: 600))
        let prompt = ScreenTableFilter.Window(pid: 9, rect: CGRect(x: 250, y: 80, width: 300, height: 150), layer: 8)
        let panel = ScreenTableFilter.Window(pid: 9, rect: CGRect(x: 250, y: 80, width: 300, height: 150), layer: 3)
        let other = ScreenTableFilter.Window(pid: 9, rect: CGRect(x: 250, y: 80, width: 300, height: 150))
        for w in [prompt, panel, other] {
            #expect(!ScreenTableFilter.uncovered(row, layer: nil, pid: 5, windows: [w, mine]))
        }
        // Behind its own window, or only touching the edge: not covered.
        #expect(ScreenTableFilter.uncovered(row, layer: nil, pid: 5, windows: [mine, prompt]))
        let edge = ScreenTableFilter.Window(pid: 9, rect: CGRect(x: 400, y: 80, width: 100, height: 150), layer: 8)
        #expect(ScreenTableFilter.uncovered(row, layer: nil, pid: 5, windows: [edge, mine]))
        // A fully uncovered element beside the prompt is kept.
        let button = ElementSnapshot(role: "AXButton", name: "Bold", frame: [10, 10, 30, 16], enabled: true, pid: 5)
        #expect(ScreenTableFilter.uncovered(button, layer: nil, pid: 5, windows: [prompt, mine]))
        // An open menu item half over another app's normal window stays; half under a prompt it does not.
        let item = ElementSnapshot(role: "AXMenuItem", name: "Copy", frame: [200, 100, 100, 20], enabled: true, pid: 5)
        #expect(ScreenTableFilter.uncovered(item, layer: "menu", pid: 5, windows: [other, mine]))
        #expect(!ScreenTableFilter.uncovered(item, layer: "menu", pid: 5, windows: [prompt, mine]))
    }

    @Test func theDockTheMenuBarAndInvisibleWindowsNeverCover() {
        #expect(ScreenTableFilter.covers(layer: 0, alpha: 1))
        #expect(ScreenTableFilter.covers(layer: 3, alpha: 1))  // floating
        #expect(ScreenTableFilter.covers(layer: 8, alpha: 1))  // modal panel, system prompts
        #expect(ScreenTableFilter.covers(layer: 101, alpha: 1))  // another app's pop-up menu
        #expect(!ScreenTableFilter.covers(layer: 20, alpha: 1))  // Dock
        #expect(!ScreenTableFilter.covers(layer: 24, alpha: 1))  // menu bar
        #expect(!ScreenTableFilter.covers(layer: 25, alpha: 1))  // status items
        #expect(!ScreenTableFilter.covers(layer: 0, alpha: 0))  // drawn nowhere
        #expect(!ScreenTableFilter.covers(layer: -2_147_483_624, alpha: 1))  // desktop picture
    }

    @Test func aPasswordManagerNeverGivesAWholeScreenTable() {
        #expect(ClientSession.hidesTable(bundleID: "com.1password.1password", appName: "1Password", hidePasswordManagers: true))
        #expect(ClientSession.hidesTable(bundleID: "com.apple.keychainaccess", appName: nil, hidePasswordManagers: true))
        #expect(ClientSession.hidesTable(bundleID: nil, appName: "Bitwarden", hidePasswordManagers: true))
        #expect(!ClientSession.hidesTable(bundleID: "com.1password.1password", appName: "1Password", hidePasswordManagers: false))
        #expect(!ClientSession.hidesTable(bundleID: "com.apple.Notes", appName: "Notes", hidePasswordManagers: true))
    }
}

/// A value shared with the AX queue.
private final class Locked<T>: @unchecked Sendable {
    private var value: T
    private let lock = NSLock()
    init(_ v: T) { value = v }
    func get() -> T { lock.lock(); defer { lock.unlock() }; return value }
    func set(_ v: T) { lock.lock(); value = v; lock.unlock() }
}
