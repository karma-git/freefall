import CoreGraphics
import Foundation
import Testing
@testable import FreefallCore

/// Which windows count as password managers: FixtureApp windows listed under
/// the bundle ids and names of those apps, as CGWindowListCopyWindowInfo
/// reports them.
@Suite struct PasswordManagersTests {
    static func window(_ pid: Int32, _ owner: String, _ title: String = "", _ r: CGRect, onscreen: Bool = true) -> [String: Any] {
        [kCGWindowOwnerPID as String: NSNumber(value: pid), kCGWindowOwnerName as String: owner,
         kCGWindowName as String: title, kCGWindowIsOnscreen as String: onscreen,
         kCGWindowBounds as String: r.dictionaryRepresentation as NSDictionary]
    }

    @Test func knownAppsMatchByBundleIDOrName() {
        for (bundle, name) in [("com.1password.1password", "FixtureApp"), ("com.bitwarden.desktop", "FixtureApp"),
                               ("org.keepassxc.keepassxc", "FixtureApp"), ("com.apple.keychainaccess", "FixtureApp"),
                               ("com.apple.Passwords", "FixtureApp"), ("com.apple.SecurityAgent", "FixtureApp"),
                               ("ai.freefall.fixture", "1Password 7"), ("ai.freefall.fixture", "Dashlane"),
                               ("ai.freefall.fixture", "LastPass"), ("ai.freefall.fixture", "Proton Pass"),
                               ("ai.freefall.fixture", "KeePassXC"), ("ai.freefall.fixture", "Keychain Access"),
                               ("ai.freefall.fixture", "Passwords")] {
            #expect(PasswordManagers.matches(bundleID: bundle, appName: name, title: "FixtureApp"), "\(bundle) \(name)")
        }
        #expect(PasswordManagers.matches(bundleID: "com.apple.systempreferences", appName: "System Settings", title: "Passwords"))
        #expect(!PasswordManagers.matches(bundleID: "com.apple.systempreferences", appName: "System Settings", title: "Wi-Fi"))
        #expect(!PasswordManagers.matches(bundleID: "ai.freefall.fixture", appName: "FixtureApp", title: "Bitwarden"))
        #expect(!PasswordManagers.matches(bundleID: nil, appName: nil, title: nil))
    }

    /// Whole-screen element tables: none for System Settings' Passwords pane
    /// (by its extension's identifier in any language, or a Passwords window
    /// title), none for the app in front while Secure Input is on, whatever
    /// the hide setting; password managers only while hiding them is on.
    @Test func tablesSkipThePasswordsPaneAndSecureInput() {
        let settings = "com.apple.systempreferences"
        typealias S = PasswordManagers.Showing
        let byID = S(windowTitles: ["Contraseñas"], identifiers: ["com.apple.Passwords-Settings.extension"])
        #expect(PasswordManagers.hidesTable(bundleID: settings, appName: "Ajustes del Sistema", hidePasswordManagers: false, showing: byID))
        #expect(PasswordManagers.hidesTable(bundleID: settings, appName: "System Settings", hidePasswordManagers: false,
                                            showing: S(windowTitles: ["Passwords"])))
        #expect(!PasswordManagers.hidesTable(bundleID: settings, appName: "System Settings", hidePasswordManagers: true,
                                             showing: S(windowTitles: ["Wi-Fi"], identifiers: ["com.apple.wifi-settings-extension"])))
        #expect(!PasswordManagers.hidesTable(bundleID: "com.apple.Notes", appName: "Notes", hidePasswordManagers: true,
                                             showing: S(identifiers: ["passwords-list"])), "only System Settings by pane")
        #expect(PasswordManagers.hidesTable(bundleID: "com.apple.Safari", appName: "Safari", hidePasswordManagers: false,
                                            showing: S(secureInput: true, front: true)))
        #expect(!PasswordManagers.hidesTable(bundleID: "com.apple.Safari", appName: "Safari", hidePasswordManagers: false,
                                             showing: S(secureInput: true, front: false)), "another app takes the secret")
        #expect(PasswordManagers.hidesTable(bundleID: "com.bitwarden.desktop", appName: "Bitwarden", hidePasswordManagers: true))
        #expect(!PasswordManagers.hidesTable(bundleID: "com.bitwarden.desktop", appName: "Bitwarden", hidePasswordManagers: false))
    }

    @Test func rectsListOnlyOnScreenPasswordManagerWindows() {
        let vault = CGRect(x: 100, y: 80, width: 400, height: 300)
        let prompt = CGRect(x: 700, y: 200, width: 300, height: 180)
        let windows = [
            Self.window(10, "FixtureApp", "FixtureApp", CGRect(x: 0, y: 0, width: 800, height: 600)),
            Self.window(11, "FixtureApp", "Vault", vault),  // a FixtureApp run as 1Password (bundle id)
            Self.window(12, "Bitwarden", "", CGRect(x: 0, y: 0, width: 50, height: 50), onscreen: false),
            Self.window(13, "SecurityAgent", "", prompt),
        ]
        let bundles: [pid_t: String] = [10: "ai.freefall.fixture", 11: "com.1password.1password", 13: "com.apple.SecurityAgent"]
        #expect(PasswordManagers.rects(windows) { bundles[$0] } == [vault, prompt])
    }

    /// A window in front: layer 0, fully opaque, shared with capture.
    static func front(_ pid: Int32, _ r: CGRect, alpha: Double = 1, shared: Int = 1, layer: Int = 0,
                      owner: String = "FixtureApp", title: String = "FixtureApp") -> [String: Any] {
        var w = window(pid, owner, title, r)
        w[kCGWindowLayer as String] = NSNumber(value: layer)
        w[kCGWindowAlpha as String] = NSNumber(value: alpha)
        w[kCGWindowSharingState as String] = NSNumber(value: shared)
        return w
    }

    @Test func aVaultUnderAnotherWindowIsHiddenOnlyWhereItShows() {
        // Front to back: the FixtureApp window (a Private-mode target) over
        // the right part of a 1Password window. Windows that do not hide what
        // is behind them in the frame cover nothing: Freefall's own (left out
        // of capture), a translucent one and one not shared with capture.
        let vault = CGRect(x: 0, y: 0, width: 400, height: 300)
        let windows = [
            Self.front(99, CGRect(x: 0, y: 0, width: 100, height: 100)),  // Freefall itself
            Self.front(12, CGRect(x: 0, y: 200, width: 100, height: 100), alpha: 0.5),
            Self.front(13, CGRect(x: 100, y: 0, width: 50, height: 50), shared: 0),
            Self.front(10, CGRect(x: 200, y: 0, width: 600, height: 400)),
            Self.window(11, "FixtureApp", "Vault", vault),
        ]
        let bundles: [pid_t: String] = [11: "com.1password.1password"]
        #expect(PasswordManagers.rects(windows, me: 99) { bundles[$0] } == [CGRect(x: 0, y: 0, width: 200, height: 300)])
        // Covered whole: nothing to black out.
        let covered = [Self.front(10, CGRect(x: -10, y: -10, width: 500, height: 500)), Self.window(11, "FixtureApp", "Vault", vault)]
        #expect(PasswordManagers.rects(covered, me: 99) { bundles[$0] }.isEmpty)
    }

    @Test func privateModeTargetVaultIsNotCarvedByAnotherAppsWindow() {
        // Private mode captures only the bound process's pixels: an opaque
        // window of another app in front of 1Password is not in the frame.
        let vault = CGRect(x: 0, y: 0, width: 400, height: 300)
        let bundles: [pid_t: String] = [11: "com.1password.1password"]
        let vaultWindow = Self.window(11, "FixtureApp", "Vault", vault)
        let partial = [
            Self.front(10, CGRect(x: 200, y: 0, width: 600, height: 400), owner: "Safari", title: "Safari"),
            vaultWindow,
        ]
        #expect(PasswordManagers.rects(partial, capturedPID: 11) { bundles[$0] } == [vault])
        let covered = [
            Self.front(10, CGRect(x: -10, y: -10, width: 500, height: 500), owner: "Safari", title: "Safari"),
            vaultWindow,
        ]
        #expect(PasswordManagers.rects(covered, capturedPID: 11) { bundles[$0] } == [vault])
    }

    @Test func privateModeTargetsOwnWindowStillCoversItsVault() {
        // Sharing System Settings (pid 50): Safari (pid 10) in front of both
        // windows is not captured and covers nothing, but System Settings's
        // own "Wi-Fi" window in front of "Passwords" covers its half.
        let vault = CGRect(x: 0, y: 0, width: 400, height: 300)
        let windows = [
            Self.front(10, CGRect(x: 0, y: 0, width: 800, height: 600), owner: "Safari", title: "Safari"),
            Self.front(50, CGRect(x: 0, y: 0, width: 200, height: 300),
                       owner: "System Settings", title: "Wi-Fi"),
            Self.window(50, "System Settings", "Passwords", vault),
        ]
        let bundles: [pid_t: String] = [10: "com.apple.Safari", 50: "com.apple.systempreferences"]
        #expect(PasswordManagers.rects(windows, capturedPID: 50) { bundles[$0] } == [CGRect(x: 200, y: 0, width: 200, height: 300)])
        #expect(PasswordManagers.rects(windows) { bundles[$0] }.isEmpty)
    }

    @Test func privateModeTargetsOwnNonCoveringWindowsDoNotCarveItsVault() {
        // Sharing System Settings (pid 50): its own see-through, unshared or
        // non-layer-0 window in front of "Passwords" is not captured covering
        // it, so the vault stays fully masked. An opaque shared layer-0
        // window of the target does cover it.
        let vault = CGRect(x: 0, y: 0, width: 400, height: 300)
        let vaultWindow = Self.window(50, "System Settings", "Passwords", vault)
        let bundles: [pid_t: String] = [50: "com.apple.systempreferences"]
        let front = CGRect(x: 0, y: 0, width: 200, height: 300)
        for w in [
            Self.front(50, front, alpha: 0.5, owner: "System Settings", title: "Wi-Fi"),
            Self.front(50, front, shared: 0, owner: "System Settings", title: "Wi-Fi"),
            Self.front(50, front, layer: 25, owner: "System Settings", title: "Wi-Fi"),
        ] {
            #expect(PasswordManagers.rects([w, vaultWindow], capturedPID: 50) { bundles[$0] } == [vault])
        }
        let opaque = Self.front(50, front, owner: "System Settings", title: "Wi-Fi")
        #expect(PasswordManagers.rects([opaque, vaultWindow], capturedPID: 50) { bundles[$0] }
                == [CGRect(x: 200, y: 0, width: 200, height: 300)])
    }

    @Test func privateModeNormalTargetStillCoversABackgroundVault() {
        // Sharing FixtureApp (pid 10) in front of 1Password (pid 11): the
        // target's own window is in the frame, so it covers the vault and is
        // never blacked out.
        let vault = CGRect(x: 0, y: 0, width: 400, height: 300)
        let windows = [
            Self.front(10, CGRect(x: -10, y: -10, width: 500, height: 500)),
            Self.window(11, "FixtureApp", "Vault", vault),
        ]
        let bundles: [pid_t: String] = [11: "com.1password.1password"]
        #expect(PasswordManagers.rects(windows, capturedPID: 10) { bundles[$0] }.isEmpty)
    }

    @Test func visiblePartsLeaveOnlyWhatShows() {
        let r = CGRect(x: 0, y: 0, width: 100, height: 100), hole = CGRect(x: 40, y: 40, width: 20, height: 20)
        let parts = PasswordManagers.visibleParts(r, above: [hole])
        let area: CGFloat = parts.map { $0.width * $0.height }.reduce(0, +)
        let expected: CGFloat = 100 * 100 - 20 * 20
        #expect(area == expected)
        #expect(parts.allSatisfy { $0.intersection(hole).isEmpty })
    }
}
