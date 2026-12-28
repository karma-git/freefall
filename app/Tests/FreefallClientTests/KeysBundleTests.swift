import AppKit
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// client.state names the app key lines go to (`keys_bundle`), so the brain
/// counts a focus report only when it was read in that app: in Background
/// mode the target may be behind another app, with no frontmost_bundle.
@Suite struct KeysBundleTests {
    @Test func theKeysBundleIsTheBundleIdOrNothing() {
        #expect(ClientSession.keysBundle("com.apple.Notes") == "com.apple.Notes")
        #expect(ClientSession.keysBundle(nil) == nil)
        #expect(ClientSession.keysBundle("") == nil)
        #expect(ClientSession.keysBundle(String(repeating: "a", count: 256)) == nil)
    }

    @Test func clientStateEncodesTheKeysBundle() throws {
        var state = ClientState(held: [], frontmostApp: "Safari", pointerX: 0, pointerY: 0,
                                axFocus: (role: "AXTextArea", title: "Body"), focusBundle: "com.apple.Notes")
        state.keys_bundle = "com.apple.Notes"
        let obj = try JSONSerialization.jsonObject(with: JSONEncoder().encode(state)) as? [String: Any]
        #expect(obj?["keys_bundle"] as? String == "com.apple.Notes")
        #expect((obj?["ax_focus"] as? [String: Any])?["bundle"] as? String == "com.apple.Notes")
        #expect(obj?["frontmost_bundle"] == nil)  // the target is behind: keys do not go to the app in front
    }
}
