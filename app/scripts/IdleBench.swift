// Build and run with bench-idle.sh. Count process CPU (user + system),
// excluding WindowServer and GPU. Overlay runs on the real AppKit run loop.
// For the capture path time emit alone, with synthetic pixels and mask probes.
import AppKit
import Combine
import CoreVideo
@testable import FreefallClient
import FreefallCore

func cpu() -> Double {
    var usage = rusage()
    precondition(getrusage(RUSAGE_SELF, &usage) == 0)
    return Double(usage.ru_utime.tv_sec + usage.ru_stime.tv_sec)
        + Double(usage.ru_utime.tv_usec + usage.ru_stime.tv_usec) / 1e6
}

func report(_ scenario: String, _ wall: Double, _ used: Double, _ count: Int) {
    precondition(count > 0 && wall > 0 && used > 0)
    print("\(CommandLine.arguments[1]),\(CommandLine.arguments[2]),\(scenario),\(wall),\(used),\(count),\(NSScreen.screens.count)")
    fflush(stdout)
}

func capture() {
    let w = 1280, h = 831
    let area = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: Double(w), heightPt: Double(h), scale: 1)
    var buffer: CVPixelBuffer?
    precondition(CVPixelBufferCreate(nil, w, h, kCVPixelFormatType_32BGRA, nil, &buffer) == kCVReturnSuccess)
    let pb = buffer!
    precondition(CVPixelBufferLockBaseAddress(pb, []) == kCVReturnSuccess)
    for y in 0..<h {
        let row = CVPixelBufferGetBaseAddress(pb)!.advanced(by: y * CVPixelBufferGetBytesPerRow(pb))
            .assumingMemoryBound(to: UInt32.self)
        for x in 0..<w {
            row[x] = (y % 32 < 12 && x % 140 < 80) ? 0xff32455a : 0xffeff2f5
        }
    }
    CVPixelBufferUnlockBaseAddress(pb, [])
    var frames = 0
    let c = ScreenCapturer(options: CaptureOptions(), clock: SessionClock()) {
        precondition(!$0.jpeg.isEmpty)
        frames += 1
    }
    c.secureFields = { _ in .mask([]) }
    c.passwordManagerWindows = { [] }
    for heartbeat in [true, false] {
        let change = heartbeat ? [] : [0, 0, w, h]
        func emit() {
            autoreleasepool { c.emit(pb, width: w, height: h, changed: change, area: area) }
        }
        for _ in 0..<10 { emit() }
        frames = 0
        let start = BuddyModel.now, before = cpu()
        for _ in 0..<120 { emit() }
        let used = cpu() - before
        precondition(frames == 120)
        report(heartbeat ? "heartbeat" : "forced_encode", BuddyModel.now - start, used, frames)
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let overlay = OverlayController()
var ticks = 0
let observation = overlay.model.$pose.dropFirst().sink { _ in ticks += 1 }
let scenarios = ["visible", "hidden", "animated"]

func measure(_ index: Int) {
    if index == scenarios.count {
        overlay.hide()
        observation.cancel()
        DispatchQueue.main.asyncAfter(deadline: .now() + 1) {
            capture()
            exit(0)
        }
        return
    }
    let scenario = scenarios[index]
    overlay.model.visible = scenario != "hidden"
    // The animation is a visual effect only. No mouse event is posted.
    let ripple = scenario == "animated" ? Timer.scheduledTimer(withTimeInterval: 0.4, repeats: true) { _ in
        overlay.model.clickRipple(at: CGPoint(x: 120, y: 120))
    } : nil
    DispatchQueue.main.asyncAfter(deadline: .now() + 2) {
        ticks = 0
        let start = BuddyModel.now, before = cpu()
        DispatchQueue.main.asyncAfter(deadline: .now() + 6) {
            let used = cpu() - before
            report(scenario, BuddyModel.now - start, used, ticks)
            ripple?.invalidate()
            measure(index + 1)
        }
    }
}

DispatchQueue.main.async {
    precondition(!NSScreen.screens.isEmpty)
    overlay.show()
    precondition(overlay.panels.allSatisfy { $0.isVisible })
    measure(0)
}
app.run()
