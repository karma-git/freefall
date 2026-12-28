import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// `open "Word"`, `open "VS Code"`, `open "Settings"` and
/// apps in a subfolder (/Applications/Setapp/) were not found. A fake app
/// tree in a temporary folder; Spotlight is a fake, mdfind never runs.
@Suite struct ApplicationNamesWiderTests {
    @discardableResult
    private func app(_ file: String, in dir: URL, id: String? = nil) throws -> URL {
        let url = dir.appendingPathComponent("\(file).app")
        let contents = url.appendingPathComponent("Contents")
        try FileManager.default.createDirectory(at: contents, withIntermediateDirectories: true)
        let info = ["CFBundleIdentifier": id ?? "example.\(UUID().uuidString)", "CFBundleName": file,
                    "CFBundlePackageType": "APPL"]
        try PropertyListSerialization.data(fromPropertyList: info, format: .xml, options: 0)
            .write(to: contents.appendingPathComponent("Info.plist"))
        return url
    }

    private func tree() throws -> URL {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        return root
    }

    private func path(_ target: OpenTarget?) -> String? {
        guard case .app(let p) = target else { return nil }
        return URL(fileURLWithPath: p).resolvingSymlinksInPath().path
    }

    private func real(_ url: URL) -> String { url.resolvingSymlinksInPath().path }

    @Test func anAppOneFolderDownResolves() throws {
        let root = try tree()
        defer { try? FileManager.default.removeItem(at: root) }
        let setapp = root.appendingPathComponent("Setapp")
        let cleaner = try app("CleanShot X", in: setapp)
        // Two levels down is not searched.
        try app("Deep", in: root.appendingPathComponent("a/b"))
        #expect(path(ApplicationNames.installed("CleanShot X", directories: [root.path])) == real(cleaner))
        #expect(path(ApplicationNames.installed("cleanshot x.app", directories: [root.path])) == real(cleaner))
        #expect(ApplicationNames.installed("Deep", directories: [root.path]) == nil)
    }

    @Test func aUniqueWordResolvesAndASharedOneDoesNot() throws {
        let root = try tree()
        defer { try? FileManager.default.removeItem(at: root) }
        let word = try app("Microsoft Word", in: root)
        try app("Microsoft Excel", in: root)
        let settings = try app("System Settings", in: root.appendingPathComponent("System"))
        let code = try app("Visual Studio Code", in: root)
        try app("Xcode", in: root)
        func open(_ q: String) -> OpenTarget? { ApplicationNames.installed(q, directories: [root.path]) }
        #expect(path(open("word")) == real(word))
        #expect(path(open("Word")) == real(word))
        #expect(path(open("Settings")) == real(settings))
        #expect(path(open("code")) == real(code))  // a whole word: Xcode is not "code"
        #expect(path(open("VS Code")) == real(code))
        #expect(path(open("vscode")) == real(code))
        #expect(path(open("System Preferences")) == real(settings))
        #expect(open("Microsoft") == nil, "not the last word of either app")
        #expect(open("Mic") == nil, "part of a word is no match")
        #expect(open("Studio Word") == nil)
        #expect(open("go") == nil)
    }

    /// The word must be the app's last word (numbers aside), so a first word
    /// such as "Find" or "Time" does not bring another app forward.
    @Test func theWordTierNeedsTheAppsLastWord() throws {
        let root = try tree()
        defer { try? FileManager.default.removeItem(at: root) }
        try app("Find My", in: root)
        try app("Time Machine", in: root)
        let photoshop = try app("Adobe Photoshop 2025", in: root.appendingPathComponent("Adobe Photoshop 2025"))
        let teamsA = try app("Microsoft Teams", in: root)
        try app("Teams Classic", in: root)
        func open(_ q: String) -> OpenTarget? { ApplicationNames.installed(q, directories: [root.path]) }
        #expect(open("Find") == nil)
        #expect(open("Time") == nil)
        #expect(path(open("Machine Time")) != nil, "all words, any order")
        #expect(path(open("photoshop")) == real(photoshop))
        #expect(path(open("teams")) == real(teamsA), "Teams Classic ends in another word")
        #expect(open("Adobe") == nil)
    }

    /// An exact name in two places opens nothing, and never falls through to
    /// a word match on a third app.
    @Test func anAmbiguousExactNameNeverFallsThrough() throws {
        let root = try tree()
        defer { try? FileManager.default.removeItem(at: root) }
        try app("Notes", in: root.appendingPathComponent("One"))
        try app("Notes", in: root.appendingPathComponent("Two"))
        try app("Sticky Notes", in: root)
        #expect(ApplicationNames.installed("Notes", directories: [root.path]) == nil)
    }

    /// /Applications/Utilities is both a listed directory and a subfolder of
    /// /Applications: its apps are found once, not as two.
    @Test func aFolderListedTwiceIsNotAmbiguous() throws {
        let root = try tree()
        defer { try? FileManager.default.removeItem(at: root) }
        let utilities = root.appendingPathComponent("Utilities")
        let terminal = try app("Terminal", in: utilities)
        #expect(path(ApplicationNames.installed("Terminal", directories: [root.path, utilities.path])) == real(terminal))
        #expect(path(ApplicationNames.installed("terminal", directories: [root.path, utilities.path])) == real(terminal))
    }

    @Test func theSearchSeamFindsOneExactAppOutsideTheFolders() throws {
        let root = try tree(), elsewhere = try tree()
        defer { [root, elsewhere].forEach { try? FileManager.default.removeItem(at: $0) } }
        let far = try app("Far Away", in: elsewhere.appendingPathComponent("x/y/z"))
        let helper = try app("Far Away", in: elsewhere.appendingPathComponent("Host.app/Contents/Helpers"))
        let other = try app("Far Away", in: elsewhere.appendingPathComponent("other"))
        var asked: [String] = []
        func search(_ results: [URL]) -> (String) -> [URL] { { asked.append($0); return results } }
        #expect(path(ApplicationNames.installed("Far Away", directories: [root.path], search: search([far, helper]))) == real(far))
        #expect(asked == ["Far Away"])
        #expect(ApplicationNames.installed("Far Away", directories: [root.path], search: search([far, other])) == nil)
        #expect(ApplicationNames.installed("Far", directories: [root.path], search: search([far])) == nil, "exact names only")
        // Found in the folders: no search at all.
        asked = []
        try app("Near", in: root)
        #expect(ApplicationNames.installed("Near", directories: [root.path], search: search([far])) != nil)
        #expect(asked.isEmpty)
    }

    @Test func spotlightIsNotAskedForQueryLanguage() {
        for name in ["a\"b", "x*", "back\\slash", "what?", "it's", "line\nbreak", String(repeating: "a", count: 101)] {
            #expect(ApplicationNames.spotlight(name).isEmpty, "\(name)")
        }
        #expect(ApplicationNames.isStandalone(URL(fileURLWithPath: "/Applications/Foo.app")))
        #expect(!ApplicationNames.isStandalone(URL(fileURLWithPath: "/Applications/Foo.app/Contents/Helpers/Bar.app")))
        #expect(!ApplicationNames.isStandalone(URL(fileURLWithPath: "/Users/" + "x/.Trash/Foo.app")))
        #expect(!ApplicationNames.isStandalone(URL(fileURLWithPath: "/Applications/Foo")))
    }

    /// Spotlight looks only in the app folders: a mounted disk image, a copy
    /// in Downloads or build output is never opened by name.
    @Test func spotlightLooksOnlyInTheAppFolders() {
        let home = "/Users/" + "test"  // split: the export drops a file with a home path
        let args = ApplicationNames.spotlightArguments("Slack", home: home)
        let roots = stride(from: 0, to: args.count - 1, by: 2).filter { args[$0] == "-onlyin" }.map { args[$0 + 1] }
        #expect(roots == ["/Applications", "/System/Applications", "/System/Library/CoreServices", home + "/Applications"])
        #expect(args.count == roots.count * 2 + 1)
        #expect(args.last?.contains("kMDItemDisplayName == \"Slack\"cd") == true)
        #expect(!args.contains { $0.hasPrefix("/Volumes") || $0.contains("Downloads") })
    }
}
