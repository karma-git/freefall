import Foundation
import Testing
@testable import FreefallCore

/// ax_focus names the app it was read in (capability `focus.bundle`), so the
/// brain never takes a read from the app in front before a switch for the
/// app in front now.
@Suite struct FocusBundleTests {
    private func focusJSON(_ state: ClientState) throws -> [String: Any] {
        let data = try JSONEncoder().encode(state)
        let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any]
        return obj?["ax_focus"] as? [String: Any] ?? [:]
    }

    @Test func theFocusReportNamesTheAppItWasReadIn() throws {
        let state = ClientState(held: [], frontmostApp: "Mail", pointerX: 0, pointerY: 0,
                                axFocus: (role: "AXTextField", title: "To:"), focusAfterCmd: "c_000000000002",
                                focusBundle: "com.apple.mail")
        let focus = try focusJSON(state)
        #expect(focus["bundle"] as? String == "com.apple.mail")
        #expect(focus["after_cmd"] as? String == "c_000000000002")
    }

    @Test func aReadOfNoKnownAppSendsNoBundle() throws {
        let state = ClientState(held: [], frontmostApp: nil, pointerX: 0, pointerY: 0,
                                axFocus: (role: "AXList", title: "icon view"))
        #expect(try focusJSON(state)["bundle"] == nil)
    }

    @Test func theClientSaysItsFocusReportsNameTheirApp() {
        #expect(Freefall.capabilities.contains("focus.bundle"))
    }
}
