import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// A confirmation is always drawn (public #3211: "Waiting for you" with no
/// control, and the ask timed out). Before, the pill was drawn only with the
/// buddy shown and its tip on or near the screen, so Show the buddy off, or
/// a tip off every screen, left the question with nothing to click. The
/// label pill still goes with the buddy. Nothing is posted and the overlay
/// is never shown.
@MainActor
@Suite struct PillSlotTests {
    /// The old rule, for the before/after cases below.
    static func drewBefore(buddyVisible: Bool, tipNear: Bool, owns: Bool) -> Bool { buddyVisible && tipNear && owns }

    @Test func aQuestionIsDrawnWithTheBuddyHiddenOrItsTipOffScreen() {
        // (buddy shown, tip near this screen) for an open question: drawn now in every case, before only in the first.
        for (visible, near) in [(true, true), (false, true), (true, false), (false, false)] {
            #expect(OverlayRootView.drawsPill(buddyVisible: visible, asking: true, tipNear: near, owns: true),
                    "question, buddy \(visible), tip near \(near)")
            #expect(Self.drewBefore(buddyVisible: visible, tipNear: near, owns: true) == (visible && near))
        }
        // The label goes with the buddy, as before.
        #expect(OverlayRootView.drawsPill(buddyVisible: true, asking: false, tipNear: true, owns: true))
        #expect(!OverlayRootView.drawsPill(buddyVisible: false, asking: false, tipNear: true, owns: true))
        #expect(!OverlayRootView.drawsPill(buddyVisible: true, asking: false, tipNear: false, owns: true))
        // One screen only: a screen that does not own the pill never draws it.
        #expect(!OverlayRootView.drawsPill(buddyVisible: true, asking: true, tipNear: true, owns: false))
    }

    /// A tip far off every screen: the nearest screen owns the pill, and its
    /// centre is inside that screen's visible frame, so Cancel and Now can be
    /// clicked.
    @Test func aTipOffEveryScreenStillGivesOneScreenAPillInsideIt() {
        let main = PillPlacement.Screen(bounds: CGRect(x: 0, y: 0, width: 1440, height: 900),
                                        visible: CGRect(x: 0, y: 25, width: 1440, height: 800))
        let side = PillPlacement.Screen(bounds: CGRect(x: 1440, y: 0, width: 1920, height: 1080),
                                        visible: CGRect(x: 1440, y: 25, width: 1920, height: 1055))
        let tip = CGPoint(x: -4000, y: 6000)
        #expect(PillPlacement.owner(tip: tip, screens: [main, side]) == 0)
        let size = CGSize(width: 420, height: 34)
        let c = PillPlacement.center(body: tip, size: size, visible: main.visible)
        let pill = CGRect(x: c.x - size.width / 2, y: c.y - size.height / 2, width: size.width, height: size.height)
        #expect(main.visible.contains(pill), "pill \(pill)")
    }

    @Test func aConfirmationRequestTakesTheSlotWithTheBuddyHidden() {
        var config = SessionConfig()
        config.mode = .dryRun
        config.captureEnabled = false
        let overlay = OverlayController()
        let s = ClientSession(config: config, overlay: overlay)
        let m = overlay.model
        m.visible = false  // Settings, Show the buddy off
        #expect(PillContent.slot(for: m) == .empty)
        s.handle(Envelope(type: EventType.confirmRequest, ts: 0,
                          data: ["confirm_id": "k1", "cmd_id": "c1", "summary": "Send the message", "countdown_s": 10]))
        #expect(PillContent.slot(for: m) == .confirm)
        #expect(OverlayRootView.drawsPill(buddyVisible: m.visible, asking: m.confirm != nil, tipNear: false, owns: true),
                "drawn with the buddy hidden and its tip off screen")
        m.answerConfirm(false)
        #expect(PillContent.slot(for: m) != .confirm)
        #expect(!OverlayRootView.drawsPill(buddyVisible: m.visible, asking: m.confirm != nil, tipNear: true, owns: true),
                "answered: the pill goes with the hidden buddy again")
    }
}
