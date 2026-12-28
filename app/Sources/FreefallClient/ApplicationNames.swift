import Foundation
import FreefallCore

/// Exact names published by the application, including those for locales
/// other than the current user's. No substring or frontmost-app fallback.
enum ApplicationNames {
    /// How a name matched a bundle. `identity`: its filename, bundle
    /// identifier, or a name in its own Info.plist. `localized`: only a
    /// translated name from one of its InfoPlist.strings.
    enum Match: Equatable { case identity, localized }

    static func match(_ query: String, url: URL) -> Match? {
        func equal(_ candidate: String?) -> Bool {
            candidate?.caseInsensitiveCompare(query) == .orderedSame
        }
        if equal(url.lastPathComponent) || equal(url.deletingPathExtension().lastPathComponent) { return .identity }
        guard let bundle = Bundle(url: url) else { return nil }
        if equal(bundle.bundleIdentifier) { return .identity }
        let keys = ["CFBundleDisplayName", "CFBundleName"]
        if keys.contains(where: { equal(bundle.infoDictionary?[$0] as? String) }) { return .identity }
        for key in keys {
            for tag in bundle.localizations {
                let value: String?
                if #available(macOS 15.4, *), tag != "Base" {
                    value = bundle.localizedString(forKey: key, value: nil, table: "InfoPlist",
                                                   localizations: [Locale.Language(identifier: tag)])
                } else {
                    value = bundle.url(forResource: tag, withExtension: "lproj")
                        .flatMap { Bundle(url: $0) }?.localizedString(forKey: key, value: nil, table: "InfoPlist")
                }
                if value != key, equal(value) { return .localized }
            }
        }
        return nil
    }

    static func matches(_ query: String, url: URL) -> Bool { match(query, url: url) != nil }

    /// Fallback when the ordinary filename and running-app lookups miss.
    /// A localized name never wins over another app's identity: when any
    /// bundle matches by filename, bundle identifier or Info.plist name, only
    /// those count. Two matches at the deciding level resolve to nothing.
    /// The app `open` names on this Mac: the standard folders, then a
    /// Spotlight lookup of the exact name.
    static func installed(_ name: String) -> OpenTarget? {
        installed(name, directories: OpenTarget.appDirectories(home: FileManager.default.homeDirectoryForCurrentUser.path),
                  search: spotlight)
    }

    /// Names people and planners use for an app that has another name.
    static let aliases: [String: String] = [
        "vs code": "Visual Studio Code", "vscode": "Visual Studio Code",
        "system preferences": "System Settings",
    ]

    /// Resolves `name` to one app, tier by tier; a tier with two or more
    /// hits is ambiguous and opens nothing (a looser tier is never tried):
    /// 1. the file name, bundle id or Info.plist name, then a translated name;
    /// 2. a known other name (`aliases`);
    /// 3. every word of the name is a whole word of one app's name
    ///    ("word" is Microsoft Word, "settings" System Settings);
    /// 4. `search` (Spotlight in the app; nothing in tests), exact names only.
    /// Apps in `directories` and one folder level below them count
    /// (/Applications/Setapp/, /Applications/Microsoft Office/).
    static func installed(_ name: String, directories: [String],
                          search: (String) -> [URL] = { _ in [] }) -> OpenTarget? {
        let query = name.trimmingCharacters(in: .whitespaces)
        guard !query.isEmpty, !query.contains("/"), !query.hasPrefix("~") else { return nil }
        let apps = candidates(in: directories)
        switch exact(query, in: apps) {
        case .one(let url): return .app(path: url.path)
        case .ambiguous: return nil
        case .none: break
        }
        if let other = aliases[query.lowercased()] {
            switch exact(other, in: apps) {
            case .one(let url): return .app(path: url.path)
            case .ambiguous: return nil
            case .none: break
            }
        }
        switch byWord(query, in: apps) {
        case .one(let url): return .app(path: url.path)
        case .ambiguous: return nil
        case .none: break
        }
        if case .one(let url) = exact(query, in: search(query).filter(isStandalone)) { return .app(path: url.path) }
        return nil
    }

    enum Hit: Equatable { case none, one(URL), ambiguous }

    static func single(_ urls: [URL]) -> Hit {
        urls.isEmpty ? .none : urls.count == 1 ? .one(urls[0]) : .ambiguous
    }

    /// Apps in each directory and in its subfolders one level down, each
    /// once (/Applications/Utilities is both).
    static func candidates(in directories: [String]) -> [URL] {
        let fm = FileManager.default
        func list(_ dir: URL) -> [URL] {
            (try? fm.contentsOfDirectory(at: dir, includingPropertiesForKeys: [.isDirectoryKey],
                                         options: [.skipsHiddenFiles])) ?? []
        }
        var seen = Set<String>(), out: [URL] = []
        func add(_ url: URL) {
            if seen.insert(url.resolvingSymlinksInPath().standardizedFileURL.path).inserted { out.append(url) }
        }
        for dir in directories {
            for url in list(URL(fileURLWithPath: dir)) {
                if url.pathExtension.lowercased() == "app" {
                    add(url)
                } else if (try? url.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) == true {
                    for inner in list(url) where inner.pathExtension.lowercased() == "app" { add(inner) }
                }
            }
        }
        return out
    }

    static func exact(_ query: String, in apps: [URL]) -> Hit {
        var identity: [URL] = [], localized: [URL] = []
        for url in apps {
            switch match(query, url: url) {
            case .identity?: identity.append(url)
            case .localized?: localized.append(url)
            case nil: break
            }
        }
        return single(identity.isEmpty ? localized : identity)
    }

    static func words(_ s: String) -> [String] {
        s.lowercased().split(whereSeparator: { $0.isWhitespace || $0 == "-" || $0 == "_" }).map(String.init)
    }

    /// Every word of `query` is a whole word of the app's file name, and one
    /// of them is its last word (numbers aside): "word" is Microsoft Word,
    /// "settings" System Settings, but "find" is not Find My and "time" not
    /// Time Machine. Short queries ("a", "go") never match by word.
    static func byWord(_ query: String, in apps: [URL]) -> Hit {
        let want = words(query)
        guard !want.isEmpty, want.joined().count >= 3 else { return .none }
        return single(apps.filter { url in
            let name = words(url.deletingPathExtension().lastPathComponent)
            guard let last = name.last(where: { !$0.allSatisfy(\.isNumber) }) else { return false }
            return want.allSatisfy(Set(name).contains) && want.contains(last)
        })
    }

    /// An app bundle on its own: not one inside another app (helpers), not
    /// in the Trash.
    static func isStandalone(_ url: URL) -> Bool {
        let parts = url.standardizedFileURL.pathComponents
        guard url.pathExtension.lowercased() == "app", !parts.contains(".Trash") else { return false }
        return !parts.dropLast().contains { $0.lowercased().hasSuffix(".app") }
    }

    /// Where Spotlight looks: the app folders, any depth, and the system's
    /// own apps. Never a mounted disk image, Downloads or build output.
    static func spotlightRoots(home: String) -> [String] {
        ["/Applications", "/System/Applications", "/System/Library/CoreServices", home + "/Applications"]
    }

    static func spotlightArguments(_ name: String, home: String) -> [String] {
        spotlightRoots(home: home).flatMap { ["-onlyin", $0] }
            + ["kMDItemContentType == \"com.apple.application-bundle\" && "
                + "(kMDItemDisplayName == \"\(name)\"cd || kMDItemFSName == \"\(name).app\"cd)"]
    }

    /// Spotlight's apps with exactly this name, for one deeper in the app
    /// folders. Names with query-language characters are not searched;
    /// mdfind gets 1 s.
    static func spotlight(_ name: String) -> [URL] {
        guard !name.isEmpty, name.count <= 100,
              name.rangeOfCharacter(from: CharacterSet(charactersIn: "\"\\*?'").union(.controlCharacters)) == nil
        else { return [] }
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/mdfind")
        p.arguments = spotlightArguments(name, home: FileManager.default.homeDirectoryForCurrentUser.path)
        let out = Pipe()
        p.standardOutput = out
        p.standardError = FileHandle.nullDevice
        let done = DispatchSemaphore(value: 0)
        p.terminationHandler = { _ in done.signal() }
        guard (try? p.run()) != nil else { return [] }
        if done.wait(timeout: .now() + 1) == .timedOut {
            p.terminate()
            return []
        }
        let text = String(data: out.fileHandleForReading.readDataToEndOfFile(), encoding: .utf8) ?? ""
        return text.split(separator: "\n").prefix(20).map { URL(fileURLWithPath: String($0)) }
    }
}
