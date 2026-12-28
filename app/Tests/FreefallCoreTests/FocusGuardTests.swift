import Testing
@testable import FreefallCore

/// Return, Enter and Space are refused when focus moved into a new sheet,
/// dialog or window after the gate's read (FocusGuard).
@Suite struct FocusGuardTests {
    @Test func returnEnterAndSpaceAreGuarded() {
        #expect(FocusGuard<Int>.guards(.press(keys: ["return"])))
        #expect(FocusGuard<Int>.guards(.press(keys: ["enter"])))
        #expect(FocusGuard<Int>.guards(.press(keys: ["cmd", "return"])))
        #expect(FocusGuard<Int>.guards(.press(keys: ["space"])))
        #expect(FocusGuard<Int>.guards(.press(keys: ["spacebar"])))
        #expect(FocusGuard<Int>.guards(.hold(key: "return")))
        #expect(!FocusGuard<Int>.guards(.press(keys: ["tab"])))
        #expect(!FocusGuard<Int>.guards(.press(keys: ["cmd", "s"])))
        #expect(!FocusGuard<Int>.guards(.type(text: "hello")))
        #expect(!FocusGuard<Int>.guards(.release(key: "return")))
        // As the gate's presses_focus: Return chords of a terminal, and typed
        // text with a space or a line break.
        #expect(FocusGuard<Int>.guards(.press(keys: ["control", "m"])))
        #expect(FocusGuard<Int>.guards(.press(keys: ["ctrl", "j"])))
        #expect(!FocusGuard<Int>.guards(.press(keys: ["m"])))
        #expect(FocusGuard<Int>.guards(.type(text: "hello world")))
        #expect(FocusGuard<Int>.guards(.type(text: "done\n")))
        #expect(FocusGuard<Int>.guards(.type(text: "a\r\nb")))
        #expect(FocusGuard<Int>.guards(.type(text: "x\u{2028}")))
        #expect(!FocusGuard<Int>.guards(.type(text: "hello")))
    }

    @Test func noReadYetAllowsAnything() {
        let g = FocusGuard<Int>()
        #expect(g.allows(1, since: 10))
        #expect(g.allows(nil, since: 10))
    }

    /// Focus moved from the window (2) into the menu (5) that the window's
    /// focused pop-up opened: allowed only with that opener named.
    @Test func thePopUpsOwnMenuIsAllowedWithItsOpener() {
        var g = FocusGuard<Int>()
        g.record(2, at: 9)
        g.record(5, at: 11)
        #expect(!g.allows(5, since: 10))
        #expect(g.allows(5, since: 10, opener: 2))
        #expect(!g.allows(5, since: 10, opener: 3), "a pop-up in another container")
        g.record(7, at: 12)
        #expect(!g.allows(5, since: 10, opener: 2), "a third container since: refused")
    }

    @Test func sameContainerSinceThePlannedFrameIsAllowed() {
        var g = FocusGuard<Int>()
        g.record(1, at: 9)
        g.record(1, at: 11)
        #expect(g.allows(1, since: 10))
    }

    /// Order 1: the dialog opened after the frame the line was written on, and
    /// a read saw it before the line reached the client.
    @Test func dialogReadAfterThePlannedFrameIsRefused() {
        var g = FocusGuard<Int>()
        g.record(1, at: 9)
        g.record(2, at: 11)
        #expect(!g.allows(2, since: 10))
        #expect(!g.allows(1, since: 10))
    }

    /// Order 2: every read showed the window, and the dialog opened only
    /// after the line reached the client (the fresh read).
    @Test func dialogThatOpensAfterTheLineArrivedIsRefused() {
        var g = FocusGuard<Int>()
        g.record(1, at: 9)
        g.record(1, at: 11)
        #expect(!g.allows(2, since: 10))
    }

    /// A dialog that was already open on the planned frame is what the gate saw.
    @Test func dialogAlreadyOpenOnThePlannedFrameIsAllowed() {
        var g = FocusGuard<Int>()
        g.record(1, at: 3)
        g.record(2, at: 5)
        g.record(2, at: 9)
        g.record(2, at: 11)
        #expect(g.candidates(since: 10).map(\.t) == [5, 9, 11])
        #expect(g.allows(2, since: 10))
    }

    /// The last read before the frame may not have reached the brain yet (it
    /// goes with the next state report): the gate may have had the one before.
    @Test func theReadBeforeAnUnsentReadCountsToo() {
        var g = FocusGuard<Int>()
        g.record(1, at: 8)
        g.record(2, at: 9)
        #expect(!g.allows(2, since: 10))
    }

    @Test func focusThatCannotBeReadNowIsRefusedAfterAReadContainer() {
        var g = FocusGuard<Int>()
        g.record(1, at: 9)
        #expect(!g.allows(nil, since: 10))
    }

    @Test func onlyTheNewestReadsAreKept() {
        var g = FocusGuard<Int>(capacity: 3)
        for t in 0..<5 { g.record(t, at: Double(t)) }
        #expect(g.reads.map(\.t) == [2, 3, 4])
        // Nothing kept is before `since`: every kept read counts.
        #expect(g.candidates(since: -1).count == 3)
    }

    // MARK: - Container walk

    final class Node {
        let role: String
        let subrole: String
        let parent: Node?
        init(_ role: String, subrole: String = "", parent: Node? = nil) {
            self.role = role; self.subrole = subrole; self.parent = parent
        }
    }

    func container(_ n: Node) -> Node? {
        FocusGuard<Int>.container(of: n, parent: { $0.parent }, role: { $0.role }, subrole: { $0.subrole })
    }

    @Test func containerIsTheNearestSheetDialogOrWindow() {
        let app = Node("AXApplication")
        let window = Node("AXWindow", subrole: "AXStandardWindow", parent: app)
        let field = Node("AXTextField", parent: Node("AXGroup", parent: window))
        #expect(container(field) === window)
        let sheet = Node("AXSheet", parent: window)
        let ok = Node("AXButton", parent: sheet)
        #expect(container(ok) === sheet)
        let alert = Node("AXWindow", subrole: "AXDialog", parent: app)
        #expect(container(Node("AXButton", parent: alert)) === alert)
        let menu = Node("AXMenu", parent: window)
        #expect(container(Node("AXMenuItem", parent: menu)) === menu)
        // A web page's dialog (role dialog inside the page) counts too.
        let webDialog = Node("AXGroup", subrole: "AXApplicationDialog", parent: Node("AXWebArea", parent: window))
        #expect(container(Node("AXButton", parent: webDialog)) === webDialog)
        // A sheet or alert window that holds focus itself is its own container.
        #expect(container(sheet) === sheet)
        #expect(container(alert) === alert)
        #expect(container(window) === window)
        // Nothing but the application above: no container.
        #expect(container(Node("AXButton", parent: app)) == nil)
    }

    // MARK: - Where typed keys land (type #N key fallback)

    func fieldFocus(_ focused: Node?, _ field: Node, window: [ObjectIdentifier: Node] = [:],
                    deep: Set<ObjectIdentifier> = []) -> FocusGuard<Int>.FieldFocus {
        FocusGuard<Int>.fieldFocus(
            focused: focused, field: field,
            container: { deep.contains(ObjectIdentifier($0)) ? nil : self.container($0) },
            window: { window[ObjectIdentifier($0)] }, role: { $0.role }, subrole: { $0.subrole }, same: { $0 === $1 })
    }

    @Test func typedKeysLandInTheFieldOnlyWhenFocusSitsWithIt() {
        let app = Node("AXApplication")
        let win = Node("AXWindow", subrole: "AXStandardWindow", parent: app)
        let field = Node("AXTextField", parent: Node("AXGroup", parent: win))
        let other = Node("AXTextField", parent: win)
        #expect(fieldFocus(field, field) == .inField)
        #expect(fieldFocus(other, field) == .inField)  // same window
        #expect(fieldFocus(nil, field) == .inField)  // focus unknown

        // A sheet on the field's window, or an alert window, kept focus.
        let delete = Node("AXButton", parent: Node("AXSheet", parent: win))
        #expect(fieldFocus(delete, field) == .blocked)
        let alert = Node("AXWindow", subrole: "AXDialog", parent: app)
        #expect(fieldFocus(Node("AXButton", parent: alert), field) == .blocked)

        // Another ordinary window of the app: bring the field's window forward.
        let win2 = Node("AXWindow", subrole: "AXStandardWindow", parent: app)
        #expect(fieldFocus(Node("AXTextField", parent: win2), field) == .otherWindow)

        // An autocomplete menu of the field's own window is fine; a menu of
        // another window is not.
        let item = Node("AXMenuItem", parent: Node("AXMenu", parent: win))
        #expect(fieldFocus(item, field, window: [ObjectIdentifier(item): win, ObjectIdentifier(field): win]) == .inField)
        #expect(fieldFocus(item, field, window: [ObjectIdentifier(item): win2, ObjectIdentifier(field): win]) == .blocked)
    }

    /// A web field deeper than the walk goes: its window stands in.
    @Test func aFieldTooDeepForTheWalkUsesItsWindow() {
        let app = Node("AXApplication")
        let win = Node("AXWindow", subrole: "AXStandardWindow", parent: app)
        let field = Node("AXTextField", parent: Node("AXWebArea", parent: win))
        let delete = Node("AXButton", parent: Node("AXSheet", parent: win))
        let deep: Set = [ObjectIdentifier(field)]
        #expect(fieldFocus(delete, field, window: [ObjectIdentifier(field): win], deep: deep) == .blocked)
        // Neither container nor window readable: no evidence, type.
        #expect(fieldFocus(delete, field, deep: deep) == .inField)
    }
}
