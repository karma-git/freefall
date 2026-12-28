import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Public #2977: in Background mode a file window (Open or Save) drawn by
/// macOS's panel service ignores AX and events sent to the app's pid, yet the
/// step came back ok. Window rows and the panel's rect are fakes; nothing is
/// posted to the OS (recording poster, AX off).
@Suite struct BackgroundFileWindowTests {
    let panel = CGRect(x: 200, y: 150, width: 500, height: 400)
    let mapping = Mapping(shotW: 1000, shotH: 1000, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1000, heightPt: 1000, scale: 1))

    func executor(panels: [CGRect]) -> (Executor, RecordingPoster) {
        let poster = RecordingPoster()
        let e = Executor(mode: .background, targetApp: nil, poster: poster)
        e.preferAX = false  // never AX on a real app here
        e.frontmostPID = { 42 }  // where keys go without a point
        e.serviceFileWindows = { _ in panels }
        e.typesIntoSecureField = { false }  // not a password field (the stub pid cannot be read)
        return (e, poster)
    }

    @Test func escapeWhileAFileWindowIsOpenIsNotOk() {
        let (e, poster) = executor(panels: [panel])
        let out = e.execute(.press(keys: ["escape"]), mapping: nil)
        #expect(!out.ok)
        #expect(out.error?.hasPrefix("file_window_unreachable: ") == true)
        #expect(poster.log.isEmpty && e.postedCount == 0)
    }

    @Test func typingWhileAFileWindowIsOpenIsNotOk() {
        let (e, poster) = executor(panels: [panel])
        let out = e.execute(.type(text: "report.pdf"), mapping: nil)
        #expect(!out.ok && out.error?.hasPrefix("file_window_unreachable: ") == true)
        #expect(poster.log.isEmpty)
    }

    @Test func clickOnTheFileWindowIsNotOk() {
        // Cancel, inside the panel. The point resolves to whatever app has a
        // window there, else pid 42; the stub reports the panel for any pid.
        let (e, poster) = executor(panels: [panel])
        let out = e.execute(.click(x: 600, y: 500, button: .left, count: 1), mapping: mapping)
        #expect(!out.ok && out.error?.hasPrefix("file_window_unreachable: ") == true)
        #expect(poster.log.isEmpty)
    }

    @Test func withoutAFileWindowKeysStillGo() {
        let (e, poster) = executor(panels: [])
        let out = e.execute(.press(keys: ["escape"]), mapping: nil)
        #expect(out.ok && out.via == "pid-events")
        #expect(poster.log.map(\.0.kind) == [.keyDown, .keyUp] && poster.log.allSatisfy { $0.1 == .process(42) })
    }

    @Test func refusalCoversKeysAndPointsInsideOnly() {
        let w = [panel]
        #expect(Executor.fileWindowRefusal([OSEvent(.keyDown, key: "escape"), OSEvent(.keyUp, key: "escape")], windows: w) != nil)
        #expect(Executor.fileWindowRefusal([OSEvent(.unicode, text: "a")], windows: w) != nil)
        #expect(Executor.fileWindowRefusal([OSEvent(.mouseMove, x: 300, y: 300), OSEvent(.mouseDown, x: 300, y: 300)], windows: w) != nil)
        #expect(Executor.fileWindowRefusal([OSEvent(.scroll, x: 300, y: 300, dy: -3)], windows: w) != nil)
        // A click on the app's own window beside the panel, and releases, still go.
        #expect(Executor.fileWindowRefusal([OSEvent(.mouseMove, x: 50, y: 50), OSEvent(.mouseDown, x: 50, y: 50),
                                            OSEvent(.mouseUp, x: 50, y: 50)], windows: w) == nil)
        #expect(Executor.fileWindowRefusal([OSEvent(.keyUp, key: "shift"), OSEvent(.mouseUp, x: 300, y: 300)], windows: w) == nil)
        #expect(Executor.fileWindowRefusal([OSEvent(.keyDown, key: "escape")], windows: []) == nil)
    }

    func row(_ pid: pid_t, _ r: CGRect, alpha: Double = 1) -> [String: Any] {
        [kCGWindowOwnerPID as String: NSNumber(value: pid), kCGWindowAlpha as String: NSNumber(value: alpha),
         kCGWindowBounds as String: ["X": r.minX, "Y": r.minY, "Width": r.width, "Height": r.height] as [String: CGFloat]]
    }

    @Test func fileWindowsAreThePanelServicesInFrontOfTheApp() {
        let safari: pid_t = 10, service: pid_t = 20, other: pid_t = 30, otherService: pid_t = 21
        let safariWindow = CGRect(x: 100, y: 100, width: 800, height: 600)
        let elsewhere = CGRect(x: 1200, y: 100, width: 400, height: 300)
        let isService: (pid_t) -> Bool = { $0 == service || $0 == otherService }
        // Front to back: Safari's file sheet, another app's panel far away,
        // a hidden panel, Safari's window, another app's window.
        let info = [row(service, panel), row(otherService, elsewhere), row(service, CGRect(x: 0, y: 0, width: 50, height: 50), alpha: 0),
                    row(safari, safariWindow), row(other, CGRect(x: 1700, y: 100, width: 400, height: 300))]
        #expect(Executor.fileWindows(info, over: safari, isPanelService: isService) == [panel])
        // The other app has no panel over it (the far one is beside it); a panel behind a window does not count.
        #expect(Executor.fileWindows(info, over: other, isPanelService: isService).isEmpty)
        #expect(Executor.fileWindows([row(safari, safariWindow), row(service, panel)], over: safari, isPanelService: isService).isEmpty)
        // Aimed at the panel service itself (the app under the point): all its visible windows.
        #expect(Executor.fileWindows(info, over: service, isPanelService: isService) == [panel])
    }
}
