import CoreGraphics
import CoreVideo
import FreefallCore
import Testing
@testable import FreefallClient

struct FrameGateDriftTests {
    @Test func scrollingPastIdenticalControlsStillInvalidatesTheOldTarget() {
        // Each row has a left label, an identical checkbox and a right label.
        // Moving all rows up one changes both labels but no checkbox pixels.
        var gate = FrameGate()
        var history = FrameHistory()
        for offset in 0...1 {
            var grid = [UInt8](repeating: 240, count: FrameGate.cols * FrameGate.rows)
            for i in 0..<9 {
                let row = i + offset
                for y in (38 + 10 * i)..<(42 + 10 * i) {
                    let start = y * FrameGate.cols
                    for x in 36..<(56 + 4 * row) { grid[start + x] = 50 }
                    for x in 126..<130 { grid[start + x] = 40 }
                    for x in 172..<(222 - 4 * row) { grid[start + x] = 80 }
                }
            }
            let rect = gate.feed(grid, width: 1280, height: 800)
            history.record(seq: UInt32(offset + 1), ts: Double(offset), changedRect: rect, changedRects: gate.changedRects)
        }
        #expect(gate.changedRects?.count == 18)
        #expect(!history.isStale(seq: 1, now: 1.5, point: (640, 400)))
        #expect(history.isStale(seq: 1, now: 2, point: (640, 400)))
    }

    func corners(_ pb: CVPixelBuffer, _ value: UInt8) {
        CVPixelBufferLockBaseAddress(pb, [])
        defer { CVPixelBufferUnlockBaseAddress(pb, []) }
        let pixels = CVPixelBufferGetBaseAddress(pb)!
        for y in 0..<8 {
            let stride = CVPixelBufferGetBytesPerRow(pb)
            memset(pixels + y * stride, Int32(value), 8 * 4)
            memset(pixels + (112 + y) * stride + 152 * 4, Int32(value), 8 * 4)
        }
    }

    @Test func maskingTheCenterOverridesDistantChanges() throws {
        var frames: [CapturedFrame] = []
        let c = ScreenCapturer(options: CaptureOptions(), clock: SessionClock()) { frames.append($0) }
        c.display = SecureFieldMaskTests.area
        c.passwordManagerWindows = { [] }
        c.secureFields = { _ in .mask([]) }
        let pb = try SecureFieldMaskTests.white()
        func process() { c.process(pb, status: nil, displayTime: nil, captured: nil) }
        process()
        let center = CGRect(x: -205, y: 65, width: 10, height: 10)
        c.secureFields = { _ in .mask([center]) }
        corners(pb, 0)
        process()
        corners(pb, 255)
        process()
        try #require(frames.count == 3)
        #expect(MaskTests.luma(frames[0].jpeg).px[60 * 160 + 80] > 240)
        #expect(MaskTests.luma(frames[1].jpeg).px[60 * 160 + 80] < 10)
        #expect(frames[1].changedRect == [0, 0, 160, 120])
        #expect(frames[1].changedRects == nil)
        #expect(frames[2].changedRects?.count == 2)
        var history = FrameHistory()
        for (i, f) in frames.enumerated() {
            history.record(seq: f.seq, ts: Double(i), changedRect: f.changedRect, changedRects: f.changedRects)
        }
        #expect(history.isStale(seq: frames[0].seq, now: 3, point: (80, 60)))
        // The box around the two corner changes covers the center too.
        #expect(history.isStale(seq: frames[1].seq, now: 3, point: (80, 60)))
    }

    @Test func movingAFieldWithoutChangingItsCountInvalidatesTheOldFrameOnce() throws {
        var frames: [CapturedFrame] = []
        let c = ScreenCapturer(options: CaptureOptions(), clock: SessionClock()) { frames.append($0) }
        c.passwordManagerWindows = { [] }
        let pb = try SecureFieldMaskTests.white()
        let center = CGRect(x: -205, y: 65, width: 10, height: 10)
        let moved = center.offsetBy(dx: 20, dy: 5)
        for field in [center, moved, moved] {
            c.secureFields = { _ in .mask([field]) }
            c.lastSent = -1
            c.heartbeatIfDue(pb, area: SecureFieldMaskTests.area)
        }
        try #require(frames.count == 3)
        #expect(MaskTests.luma(frames[0].jpeg).px[60 * 160 + 80] < 10)
        let after = MaskTests.luma(frames[1].jpeg).px
        #expect(after[60 * 160 + 80] > 240 && after[70 * 160 + 120] < 10)
        #expect(frames[1].changedRect == [0, 0, 160, 120])
        #expect(frames[2].changedRect == [])
        #expect(frames.allSatisfy { $0.changedRects == nil })
    }

    @Test func aChangeLostDuringAPrivacyHoldSurvivesTheNextHeartbeat() throws {
        var frames: [CapturedFrame] = []
        let c = ScreenCapturer(options: CaptureOptions(), clock: SessionClock()) { frames.append($0) }
        c.display = SecureFieldMaskTests.area
        c.passwordManagerWindows = { [] }
        let pb = try SecureFieldMaskTests.white()
        func process() { c.process(pb, status: nil, displayTime: nil, captured: nil) }
        c.secureFields = { _ in .mask([]) }
        process()
        corners(pb, 0)
        process()
        try #require(frames.count == 2)
        #expect(frames[1].changedRects?.count == 2)
        #expect(frames[1].meta.changed_rect == [0, 0, 160, 120])
        c.secureFields = { _ in .hold(.noBounds) }
        corners(pb, 255)
        process()
        #expect(frames.count == 2)
        c.secureFields = { _ in .mask([]) }
        for _ in 0..<2 {
            c.lastSent = -1
            c.heartbeatIfDue(pb, area: c.display, captured: nil)
        }
        try #require(frames.count == 4)
        #expect(frames[2].changedRect == [0, 0, 160, 120])
        #expect(frames[2].changedRects == nil)
        #expect(frames[3].changedRect == [])
        #expect(frames[3].changedRects == nil)
    }

    @Test func returningToAnIdenticalGridKeepsTheUnreportedRange() {
        var gate = FrameGate()
        let base = [UInt8](repeating: 80, count: FrameGate.cols * FrameGate.rows)
        var grid = base
        _ = gate.feed(base, width: 1280, height: 800)
        grid[0] = 85
        #expect(gate.feed(grid, width: 1280, height: 800) == nil)
        #expect(gate.feed(base, width: 1280, height: 800) == nil)
        #expect(gate.changedRects == [])
        grid[0] = 75
        #expect(gate.feed(grid, width: 1280, height: 800) == [0, 0, 5, 5])
    }

    @Test func reportsGradualChangesAgainstTheLastChangedFrame() {
        var gate = FrameGate(threshold: 6)
        var grid = [UInt8](repeating: 80, count: FrameGate.cols * FrameGate.rows)
        let changedCell = 10 * FrameGate.cols + 9
        #expect(gate.feed(grid, width: 1280, height: 800) == [0, 0, 1280, 800])

        grid[changedCell] = 84
        #expect(gate.feed(grid, width: 1280, height: 800) == nil)
        grid[changedCell] = 88
        #expect(gate.feed(grid, width: 1280, height: 800) == [45, 50, 5, 5])
        #expect(gate.feed(grid, width: 1280, height: 800) == nil)
    }

    @Test func reportsSeparateChangesSeparately() {
        var gate = FrameGate(threshold: 6)
        var grid = [UInt8](repeating: 80, count: FrameGate.cols * FrameGate.rows)
        _ = gate.feed(grid, width: 1280, height: 800)
        #expect(gate.changedRects == nil)  // first frame: everything may have changed
        grid[2 * FrameGate.cols + 3] = 200
        grid[150 * FrameGate.cols + 240] = 200
        grid[150 * FrameGate.cols + 241] = 200
        #expect(gate.feed(grid, width: 1280, height: 800) == [15, 10, 1195, 745])
        #expect(gate.changedRects == [[15, 10, 5, 5], [1200, 750, 10, 5]])
        #expect(gate.feed(grid, width: 1280, height: 800) == nil)
        #expect(gate.changedRects == [])
    }

    @Test func aChangeElsewhereDoesNotHideASlowFade() {
        var gate = FrameGate(threshold: 6)
        var grid = [UInt8](repeating: 80, count: FrameGate.cols * FrameGate.rows)
        _ = gate.feed(grid, width: 1280, height: 800)
        let fading = 80 * FrameGate.cols + 128
        grid[fading] = 84
        grid[0] = 200
        _ = gate.feed(grid, width: 1280, height: 800)
        #expect(gate.changedRects == [[0, 0, 5, 5]])
        grid[fading] = 88
        _ = gate.feed(grid, width: 1280, height: 800)
        #expect(gate.changedRects == [[640, 400, 5, 5]])
    }

    @Test func aReversalBetweenReportedFramesMakesTheTargetStale() {
        var gate = FrameGate(threshold: 6)
        var history = FrameHistory(staleMs: 1500)
        var grid = [UInt8](repeating: 80, count: FrameGate.cols * FrameGate.rows)
        let center = 80 * FrameGate.cols + 128
        // Both later pictures are sent because the corner changes. The center
        // moves by 10 between them, even though each value is within 6 of 80.
        for (i, value) in [UInt8(80), 85, 75].enumerated() {
            grid[0] = i == 1 ? 200 : 80
            grid[center] = value
            let rect = gate.feed(grid, width: 1280, height: 800)
            #expect(rect != nil)
            history.record(seq: UInt32(i + 1), ts: Double(i), changedRect: rect, changedRects: gate.changedRects)
        }
        #expect(history.isStale(seq: 2, now: 3, point: (640, 400)))
        // Outside the box around both changes, the target is still current.
        #expect(!history.isStale(seq: 2, now: 3, point: (1000, 600)))
    }

    @Test func scatteredChangesFallBackAndResetForTheNextFrame() {
        var gate = FrameGate()
        var grid = [UInt8](repeating: 80, count: FrameGate.cols * FrameGate.rows)
        _ = gate.feed(grid, width: 1280, height: 800)
        for i in grid.indices where (i / FrameGate.cols + i % FrameGate.cols).isMultiple(of: 2) {
            grid[i] = 100
        }
        #expect(gate.feed(grid, width: 1280, height: 800) == [0, 0, 1280, 800])
        #expect(gate.changedRects == nil)
        #expect(gate.feed(grid, width: 1280, height: 800) == nil)
        grid[0] = 80
        grid[FrameGate.cols] = 100
        #expect(gate.feed(grid, width: 1280, height: 800) == [0, 0, 5, 10])
        #expect(gate.changedRects == [[0, 0, 5, 10]])
        gate.reset()
        #expect(gate.feed(grid, width: 1280, height: 800) == [0, 0, 1280, 800])
        #expect(gate.changedRects == nil)
    }
}
