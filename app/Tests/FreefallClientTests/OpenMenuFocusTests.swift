import CoreGraphics
import Testing
@testable import FreefallClient

/// real-119 keyboard path: click the Theme select, press down, press return.
/// While the list is open the keyboard moves its highlight, but the app still
/// names the pop-up button as focused, so the report said AXPopUpButton and
/// the gate treated Return as on a closed button. The report now names the
/// open menu's highlighted item. The AX tree is a stub here.
@Suite struct OpenMenuFocusTests {
    struct N {
        var role: String
        var selected = false
        var kids: [N] = []
        var name = ""
    }

    func pick(_ menus: [N]) -> String? {
        AXSearch.menuSelection(menus, items: { $0.kids }, role: { $0.role }, selected: { $0.selected })?.name
    }

    @Test func theHighlightedItemOfAnOpenMenuIsTheFocus() {
        let menu = N(role: "AXMenu", kids: [N(role: "AXMenuItem", name: "Light"), N(role: "AXMenuItem", selected: true, name: "Dark"),
                                             N(role: "AXMenuItem", name: "Automatic")])
        #expect(pick([menu]) == "Dark")
    }

    @Test func noOpenMenuOrNoHighlightLeavesTheAppsFocus() {
        #expect(pick([]) == nil, "no menu open: the pop-up button stays the focus")
        let none = N(role: "AXMenu", kids: [N(role: "AXMenuItem", name: "Light"), N(role: "AXMenuItem", name: "Dark")])
        #expect(pick([none]) == nil)
        let notItem = N(role: "AXMenu", kids: [N(role: "AXStaticText", selected: true, name: "header")])
        #expect(pick([notItem]) == nil)
    }

    /// Safari lists its open `<select>` menu under neither the app nor the
    /// pop-up (a test Mac probe): it is found by a hit test on the button,
    /// where the menu's current item sits while it is open.
    @Test func anOpenMenuIsFoundByAHitTestOnTheButton() {
        let menu = N(role: "AXMenu", name: "menu")
        let item = N(role: "AXMenuItem", name: "Light")
        let pts = AXSearch.menuProbePoints(CGRect(x: 100, y: 200, width: 120, height: 20))
        #expect(pts == [CGPoint(x: 160, y: 210), CGPoint(x: 160, y: 228)])
        let found = AXSearch.menuAt(pts, hit: { $0 == pts[0] ? item : nil }, parent: { $0.role == "AXMenuItem" ? menu : nil },
                                    role: { $0.role })
        #expect(found?.name == "menu")
        let below = AXSearch.menuAt(pts, hit: { $0 == pts[1] ? item : nil }, parent: { $0.role == "AXMenuItem" ? menu : nil },
                                    role: { $0.role })
        #expect(below?.name == "menu", "a pull-down list opens below the button")
    }

    @Test func aClosedPopUpHasNoMenuAtTheButton() {
        let button = N(role: "AXPopUpButton", name: "Theme")
        let web = N(role: "AXWebArea", name: "page")
        let pts = AXSearch.menuProbePoints(CGRect(x: 100, y: 200, width: 120, height: 20))
        let found = AXSearch.menuAt(pts, hit: { $0 == pts[0] ? button : web }, parent: { _ in nil }, role: { $0.role })
        #expect(found == nil, "closed: the report stays the pop-up button, so Return still asks")
        #expect(AXSearch.menuProbePoints(.zero).isEmpty)
    }

    @Test func theFirstMenuWithAHighlightWins() {
        let a = N(role: "AXMenu", kids: [N(role: "AXMenuItem", name: "x")])
        let b = N(role: "AXMenu", kids: [N(role: "AXMenuItem", selected: true, name: "Copy")])
        #expect(pick([a, b]) == "Copy")
    }
}
