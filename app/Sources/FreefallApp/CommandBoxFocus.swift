import AppKit

/// Puts the keyboard in the command box's ask field when the box opens.
///
/// The test Mac found that after the open shortcut the popover showed while
/// Freefall stayed in the background: nothing made the ask field first
/// responder, so typed text went elsewhere and a space pressed the gear
/// (Settings). App activation is asynchronous (and may land after the
/// popover is shown), so the focus is set now and again once the app becomes
/// active, for at most `wait` seconds.
enum CommandBoxFocus {
    static let placeholder = "Ask Freefall to do something"

    /// The ask field in `view`'s hierarchy: the editable text field with the
    /// ask placeholder, else the first editable text field.
    static func askField(in view: NSView) -> NSTextField? {
        var first: NSTextField?
        func walk(_ v: NSView) -> NSTextField? {
            if let f = v as? NSTextField, f.isEditable, !f.isHidden {
                if f.placeholderString == placeholder || f.placeholderAttributedString?.string == placeholder { return f }
                if first == nil { first = f }
            }
            for s in v.subviews { if let f = walk(s) { return f } }
            return nil
        }
        return walk(view) ?? first
    }

    /// The field is first responder: itself, or the field editor editing it.
    static func isFocused(_ field: NSTextField, in window: NSWindow) -> Bool {
        guard let r = window.firstResponder else { return false }
        if r === field { return true }
        if let editor = r as? NSTextView, editor.isFieldEditor, editor.delegate as? NSTextField === field { return true }
        return false
    }

    /// Makes `window` key and its ask field first responder. Returns true
    /// when the field has the focus.
    @discardableResult
    static func focus(_ window: NSWindow) -> Bool {
        guard let content = window.contentView else { return false }
        content.layoutSubtreeIfNeeded()
        guard let field = askField(in: content) else { return false }
        if window.isVisible { window.makeKey() }
        if !isFocused(field, in: window) { window.makeFirstResponder(field) }
        return isFocused(field, in: window)
    }

    /// Typing reaches the ask field: the window is key and the field has the focus.
    static func hasKeyboard(_ window: NSWindow) -> Bool {
        guard window.isKeyWindow, let content = window.contentView, let field = askField(in: content) else { return false }
        return isFocused(field, in: window)
    }

    /// Focuses now (after SwiftUI has built the field, on the next main-queue
    /// turn) and again when the app becomes active, if that comes within
    /// `wait` seconds. macOS may not let Freefall become active while another
    /// app holds on to it (VS Code in front: the box opened and the typing
    /// went nowhere), so activation is asked again every `retryAfter`, and if
    /// the field still does not have the keyboard after `wait`, `missed` runs
    /// (the app then says so). The miss is checked even when the app was
    /// active at first: VS Code took the front back 0.02 to 0.39 s after
    /// Freefall became active, and no note came.
    ///
    /// `activates` false: the window is a non-activating panel
    /// (`CommandBoxPanel`), key without Freefall becoming active, so
    /// activation is never asked; the focus is set again after `retryAfter`
    /// if the box lost the keyboard, and the miss is the box without it.
    /// `isActive`, `activate`, `hasKeyboard`, `after` and `center` are seams
    /// for tests.
    static func focusWhenReady(_ window: NSWindow, wait: TimeInterval = 2,
                               activates: Bool = true,
                               isActive: @escaping () -> Bool = { NSApp.isActive },
                               center: NotificationCenter = .default,
                               retryAfter: TimeInterval = 0.1,
                               activate: @escaping () -> Void = { NSApp.activate() },
                               hasKeyboard: @escaping (NSWindow) -> Bool = { CommandBoxFocus.hasKeyboard($0) },
                               after: @escaping (TimeInterval, @escaping () -> Void) -> Void = { delay, run in
                                   DispatchQueue.main.asyncAfter(deadline: .now() + delay, execute: run)
                               },
                               missed: @escaping () -> Void = {}) {
        DispatchQueue.main.async { [weak window] in
            guard let window else { return }
            focus(window)
            // Check and retry every `retryAfter` until the box has the
            // keyboard, for at most `wait`: activation (macOS 14 cooperative
            // activation may be refused while another app holds on) or key
            // status may come late, or be taken back.
            let tries = max(1, Int(wait / max(retryAfter, 0.01)) - 1)
            func retry(_ left: Int) {
                after(retryAfter) { [weak window] in
                    guard let window, window.isVisible else { return }
                    if (!activates || isActive()) && hasKeyboard(window) { return }
                    if activates && !isActive() { activate() } else { focus(window) }
                    if left > 1 { retry(left - 1) }
                }
            }
            guard activates else {
                retry(tries)
                after(wait) { [weak window] in
                    guard let window, window.isVisible, !hasKeyboard(window) else { return }
                    missed()
                }
                return
            }
            let active = isActive()
            if !active { retry(tries) }
            after(wait) { [weak window] in
                guard let window, window.isVisible, !(isActive() && hasKeyboard(window)) else { return }
                missed()
            }
            guard !active else { return }
            var token: NSObjectProtocol?
            token = center.addObserver(forName: NSApplication.didBecomeActiveNotification, object: nil,
                                       queue: .main) { [weak window] _ in
                if let token { center.removeObserver(token) }
                token = nil
                // The user went on to another window (Settings) meanwhile: leave it the keyboard.
                guard let window, NSApp.keyWindow == nil || NSApp.keyWindow === window else { return }
                focus(window)
            }
            DispatchQueue.main.asyncAfter(deadline: .now() + wait) {
                if let t = token { center.removeObserver(t) }
                token = nil
            }
        }
    }
}
