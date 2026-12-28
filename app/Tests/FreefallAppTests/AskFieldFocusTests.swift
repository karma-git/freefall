import AppKit
import FreefallClient
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

/// The test Mac: after the open shortcut (shift+cmd+space) the command box
/// showed, but nothing made its ask field first responder, so typed text
/// went elsewhere and a space pressed the gear. The real SwiftUI box in an
/// off-screen window (never ordered front); app activation is a seam. These
/// show the focus reaches the SwiftUI field; the shortcut and the activation
/// themselves are checked live on the test Mac (AX focus after the shortcut).
@MainActor
@Suite(.serialized) struct AskFieldFocusTests {
    func makeWindow(_ suite: String) throws -> (NSWindow, UserDefaults) {
        _ = NSApplication.shared
        let store = try #require(UserDefaults(suiteName: suite))
        store.removePersistentDomain(forName: suite)
        let state = AppState(store: store)
        state.keyIsSaved = { _ in true }
        state.chatgptSignIn = .missing
        state.status = .connected
        state.tasks = []
        let host = PopoverView(state: state, maximumHeight: 900).makeController()
        let window = NSWindow(contentViewController: host)
        return (window, store)
    }

    /// SwiftUI builds the text field on a later layout pass.
    func field(in window: NSWindow) async throws -> NSTextField {
        for _ in 0..<100 {
            window.contentView?.layoutSubtreeIfNeeded()
            if let v = window.contentView, let f = CommandBoxFocus.askField(in: v) { return f }
            try await Task.sleep(for: .milliseconds(10))
        }
        Issue.record("no ask field in the command box")
        throw CancellationError()
    }

    @Test func theAskFieldIsFirstResponderOnceTheBoxOpens() async throws {
        let suite = "ai.freefall.ask-focus-tests"
        let (window, store) = try makeWindow(suite)
        defer { window.orderOut(nil); store.removePersistentDomain(forName: suite) }
        let f = try await field(in: window)
        #expect(f.placeholderString == CommandBoxFocus.placeholder
            || f.placeholderAttributedString?.string == CommandBoxFocus.placeholder, "the ask field, not another one")
        window.makeFirstResponder(nil)  // whatever SwiftUI chose on its own: CommandBoxFocus must do it
        #expect(!CommandBoxFocus.isFocused(f, in: window))
        #expect(CommandBoxFocus.focus(window))
        #expect(CommandBoxFocus.isFocused(f, in: window))
    }

    /// Activation lands after the box is shown: the focus is set again when
    /// the app becomes active, once.
    @Test func theFocusIsSetAgainWhenTheAppBecomesActive() async throws {
        let suite = "ai.freefall.ask-focus-tests-2"
        let (window, store) = try makeWindow(suite)
        defer { window.orderOut(nil); store.removePersistentDomain(forName: suite) }
        let f = try await field(in: window)
        window.makeFirstResponder(nil)
        let center = NotificationCenter()
        CommandBoxFocus.focusWhenReady(window, wait: 2, isActive: { false }, center: center, activate: {}, after: { _, _ in })
        #expect(!CommandBoxFocus.isFocused(f, in: window), "deferred to the next main-queue turn")
        try await Task.sleep(for: .milliseconds(50))
        #expect(CommandBoxFocus.isFocused(f, in: window))
        // Something took the focus before activation finished.
        window.makeFirstResponder(nil)
        center.post(name: NSApplication.didBecomeActiveNotification, object: nil)
        try await Task.sleep(for: .milliseconds(50))
        #expect(CommandBoxFocus.isFocused(f, in: window))
        // Only once: a later activation does not take the focus back.
        window.makeFirstResponder(nil)
        center.post(name: NSApplication.didBecomeActiveNotification, object: nil)
        try await Task.sleep(for: .milliseconds(50))
        #expect(!CommandBoxFocus.isFocused(f, in: window))
    }

    @Test func anActiveAppIsFocusedWithNoWait() async throws {
        let suite = "ai.freefall.ask-focus-tests-3"
        let (window, store) = try makeWindow(suite)
        defer { window.orderOut(nil); store.removePersistentDomain(forName: suite) }
        let f = try await field(in: window)
        window.makeFirstResponder(nil)
        let center = NotificationCenter()
        CommandBoxFocus.focusWhenReady(window, isActive: { true }, center: center, activate: {}, after: { _, _ in })
        try await Task.sleep(for: .milliseconds(50))
        #expect(CommandBoxFocus.isFocused(f, in: window))
        window.makeFirstResponder(nil)
        center.post(name: NSApplication.didBecomeActiveNotification, object: nil)
        try await Task.sleep(for: .milliseconds(50))
        #expect(!CommandBoxFocus.isFocused(f, in: window), "no observer when the app was already active")
    }

    /// VS Code in front: macOS did not make Freefall active, so typing went to
    /// VS Code. Activation is asked once more, and if the field still lacks
    /// the keyboard after the wait, the app says so. Activation is a seam:
    /// nothing is activated here.
    @Test func withoutActivationItIsAskedAgainAndTheMissIsShown() async throws {
        let suite = "ai.freefall.ask-focus-tests-4"
        let (window, store) = try makeWindow(suite)
        defer { window.orderOut(nil); store.removePersistentDomain(forName: suite) }
        _ = try await field(in: window)
        var later: [(TimeInterval, () -> Void)] = []
        var activations = 0
        var missed = 0
        CommandBoxFocus.focusWhenReady(window, wait: 2, isActive: { false }, center: NotificationCenter(),
                                       retryAfter: 0.3, activate: { activations += 1 }, hasKeyboard: { _ in false },
                                       after: { delay, run in later.append((delay, run)) }, missed: { missed += 1 })
        try await Task.sleep(for: .milliseconds(50))
        #expect(later.map(\.0) == [0.3, 2])
        later.forEach { $0.1() }
        #expect(activations == 0, "a box no longer on screen is not retried")
        #expect(missed == 0, "the window is not visible in this test")
        // On screen (not ordered front here; isVisible is the check): the miss is shown.
        var shown = 0
        let visible = VisibleWindow(contentViewController: window.contentViewController!)
        defer { visible.orderOut(nil) }
        later = []
        CommandBoxFocus.focusWhenReady(visible, wait: 2, isActive: { false }, center: NotificationCenter(),
                                       activate: {}, hasKeyboard: { _ in false },
                                       after: { delay, run in later.append((delay, run)) }, missed: { shown += 1 })
        try await Task.sleep(for: .milliseconds(50))
        later.forEach { $0.1() }
        #expect(shown == 1)
    }

    /// macOS 14 cooperative activation can be refused while another app
    /// holds on: activation is asked again every `retryAfter` until the box
    /// has the keyboard, for at most `wait`, and no more once it has it.
    @Test func activationIsRetriedUntilTheBoxHasTheKeyboard() async throws {
        let suite = "ai.freefall.ask-focus-tests-8"
        let (window, store) = try makeWindow(suite)
        defer { window.orderOut(nil); store.removePersistentDomain(forName: suite) }
        _ = try await field(in: window)
        let visible = VisibleWindow(contentViewController: window.contentViewController!)
        defer { visible.orderOut(nil) }
        for grantedAfter in [3, Int.max] {
            var later: [(TimeInterval, () -> Void)] = []
            var activations = 0
            var active = false
            CommandBoxFocus.focusWhenReady(visible, wait: 2, isActive: { active }, center: NotificationCenter(),
                                           retryAfter: 0.1,
                                           activate: { activations += 1; if activations >= grantedAfter { active = true } },
                                           hasKeyboard: { _ in active },
                                           after: { delay, run in later.append((delay, run)) }, missed: {})
            try await Task.sleep(for: .milliseconds(50))
            var runs = 0
            while let next = later.first(where: { $0.0 == 0.1 }), runs < 100 {
                later.removeAll { $0.0 == 0.1 }
                next.1()
                runs += 1
            }
            #expect(activations == min(grantedAfter, 19), "granted after \(grantedAfter)")
        }
    }

    @Test func noMissWhenTheBoxHasTheKeyboard() async throws {
        let suite = "ai.freefall.ask-focus-tests-5"
        let (window, store) = try makeWindow(suite)
        defer { window.orderOut(nil); store.removePersistentDomain(forName: suite) }
        _ = try await field(in: window)
        var later: [() -> Void] = []
        var active = false
        var missed = 0
        let visible = VisibleWindow(contentViewController: window.contentViewController!)
        defer { visible.orderOut(nil) }
        CommandBoxFocus.focusWhenReady(visible, wait: 2, isActive: { active }, center: NotificationCenter(),
                                       activate: { active = true }, hasKeyboard: { _ in true },
                                       after: { _, run in later.append(run) }, missed: { missed += 1 })
        try await Task.sleep(for: .milliseconds(50))
        later.forEach { $0() }
        #expect(active && missed == 0)
    }
}

extension AskFieldFocusTests {
    /// VS Code in front took the front back 0.02 to 0.39 s after Freefall
    /// became active, and the missed-keyboard note never came: the check was
    /// skipped once the app had been active at first. It now runs either way.
    @Test func theMissIsShownEvenWhenTheAppWasActiveAtFirst() async throws {
        let suite = "ai.freefall.ask-focus-tests-6"
        let (window, store) = try makeWindow(suite)
        defer { window.orderOut(nil); store.removePersistentDomain(forName: suite) }
        _ = try await field(in: window)
        let visible = VisibleWindow(contentViewController: window.contentViewController!)
        defer { visible.orderOut(nil) }
        var active = true
        var later: [(TimeInterval, () -> Void)] = []
        var activations = 0
        var missed = 0
        CommandBoxFocus.focusWhenReady(visible, wait: 2, isActive: { active }, center: NotificationCenter(),
                                       activate: { activations += 1 }, hasKeyboard: { _ in false },
                                       after: { delay, run in later.append((delay, run)) }, missed: { missed += 1 })
        try await Task.sleep(for: .milliseconds(50))
        #expect(later.map(\.0) == [2], "no activation retry: the app was active")
        active = false  // VS Code took the front back
        later.forEach { $0.1() }
        #expect(missed == 1 && activations == 0)
    }

    /// The floating box is a non-activating panel: it takes the keyboard
    /// without Freefall becoming active, so activation is never asked. The
    /// focus is set again if the box lost the keyboard, and the miss is the
    /// box without the keyboard, whatever the active app.
    @Test func theNonActivatingBoxNeverAsksForActivation() async throws {
        let suite = "ai.freefall.ask-focus-tests-7"
        let (window, store) = try makeWindow(suite)
        defer { window.orderOut(nil); store.removePersistentDomain(forName: suite) }
        _ = try await field(in: window)
        let visible = VisibleWindow(contentViewController: window.contentViewController!)
        defer { visible.orderOut(nil) }
        for keyed in [false, true] {
            var later: [(TimeInterval, () -> Void)] = []
            var activations = 0
            var missed = 0
            let center = NotificationCenter()
            CommandBoxFocus.focusWhenReady(visible, wait: 2, activates: false, isActive: { false }, center: center,
                                           retryAfter: 0.3, activate: { activations += 1 }, hasKeyboard: { _ in keyed },
                                           after: { delay, run in later.append((delay, run)) }, missed: { missed += 1 })
            try await Task.sleep(for: .milliseconds(50))
            #expect(later.map(\.0) == [0.3, 2], "keyed \(keyed)")
            later.forEach { $0.1() }
            center.post(name: NSApplication.didBecomeActiveNotification, object: nil)
            #expect(activations == 0, "keyed \(keyed)")
            #expect(missed == (keyed ? 0 : 1), "keyed \(keyed)")
        }
    }

    /// A Drive run clicked the box twice and switched to Dry-run: input
    /// Freefall posted never reaches the box; a user's does.
    @Test func theBoxDropsInputFreefallPosted() throws {
        let key = try #require(CGEvent(keyboardEventSource: nil, virtualKey: 36, keyDown: true))
        let click = try #require(CGEvent(mouseEventSource: nil, mouseType: .leftMouseDown,
                                         mouseCursorPosition: CGPoint(x: 10, y: 10), mouseButton: .left))
        for e in [key, click] {
            let user = try #require(NSEvent(cgEvent: e))
            #expect(!CommandBoxPanel.drops(user))
            e.setIntegerValueField(.eventSourceUserData, value: Freefall.eventTag)
            let ours = try #require(NSEvent(cgEvent: e))
            #expect(CommandBoxPanel.drops(ours))
        }
    }

    /// The floating box's window: made non-activating at creation, and able to become key.
    @Test func theFloatingBoxIsANonActivatingPanel() {
        _ = NSApplication.shared
        let p = CommandBoxPanel.make(size: CGSize(width: 300, height: 120))
        defer { p.orderOut(nil) }
        #expect(p.styleMask.contains(.nonactivatingPanel))
        #expect(p.canBecomeKey && !p.becomesKeyOnlyIfNeeded)
    }
}

/// A window that reports itself visible without being ordered front, so no
/// window appears on the test Mac.
final class VisibleWindow: NSWindow {
    override var isVisible: Bool { true }
}
