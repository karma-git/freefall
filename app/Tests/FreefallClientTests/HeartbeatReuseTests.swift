import CoreGraphics
import CoreVideo
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// A heartbeat on an unchanged picture sends the last JPEG again, but only
/// after the same checks as any frame, and only when nothing the picture is
/// made of changed. Synthetic pixels, fields and windows: no real capture.
@Suite struct HeartbeatReuseTests {
    static let area = SecureFieldMaskTests.area  // 80x60 pt at (-240, 40), 160x120 px
    static let vault = CGRect(x: -220, y: 45, width: 20, height: 12)  // (40, 10) px, 40x24 px
    static let inVault = 20 * 160 + 60
    /// Stands in for the cached JPEG: a frame carrying it was reused, not encoded.
    static let marker = Data("reused".utf8)

    final class Box: @unchecked Sendable {
        var frames: [CapturedFrame] = []
        var verdict = SecureFieldMask.Verdict.mask([])
        var vaults: [CGRect] = []
        var windows: [(x: Double, y: Double, w: Double, h: Double)] = [(-230, 50, 40, 30)]
        var errors: [String] = []
    }

    func capturer(privateMode: Bool = false) throws -> (ScreenCapturer, Box) {
        let box = Box()
        var options = CaptureOptions()
        if privateMode {
            options.mode = .app
            options.targetApp = String(getpid())
        }
        let c = ScreenCapturer(options: options, clock: SessionClock()) { box.frames.append($0) }
        if privateMode {
            c.bound = ProcessIdentity.of(getpid())
            try #require(c.bound != nil)
        }
        c.secureFields = { _ in box.verdict }
        c.passwordManagerWindows = { box.vaults }
        c.appWindows = { _ in box.windows }
        c.onError = { box.errors.append($0) }
        return (c, box)
    }

    func heartbeat(_ c: ScreenCapturer, _ pb: CVPixelBuffer? = nil, area: DisplayGeometry = HeartbeatReuseTests.area) throws {
        c.emit(try pb ?? SecureFieldMaskTests.white(), width: 160, height: 120, changed: [], area: area)
    }

    /// One frame encoded, then its cached JPEG swapped for `marker`.
    func primed(privateMode: Bool = false) throws -> (ScreenCapturer, Box) {
        let (c, box) = try capturer(privateMode: privateMode)
        try heartbeat(c)
        #expect(box.frames.count == 1)
        let cached = c.lastEncoded != nil
        try #require(cached)
        c.lastEncoded?.jpeg = Self.marker
        return (c, box)
    }

    @Test func aHoldOrAChangedFrameReleasesTheCachedPicture() throws {
        let (c, box) = try primed()
        box.verdict = .hold(.noAccess)
        try heartbeat(c)
        #expect(box.frames.count == 1)
        #expect(c.lastEncoded == nil)
        box.verdict = .mask([])
        try heartbeat(c)
        try #require(box.frames.count == 2)
        #expect(box.frames[1].jpeg != Self.marker)
        c.emit(try SecureFieldMaskTests.white(), width: 160, height: 120, changed: [0, 0, 10, 10], area: Self.area)
        #expect(box.frames.count == 3)
        #expect(c.lastEncoded == nil)
    }

    @Test func aNonBGRABufferCannotMatchACachedPicture() throws {
        var buffer: CVPixelBuffer?
        // Adequate padding even for the old four-byte reader.
        CVPixelBufferCreate(nil, 8, 8, kCVPixelFormatType_OneComponent8,
                            [kCVPixelBufferBytesPerRowAlignmentKey: 64] as CFDictionary, &buffer)
        let pixels = try #require(buffer)
        try #require(CVPixelBufferGetBytesPerRow(pixels) >= 32)
        #expect(ScreenCapturer.digest(pixels) == nil)
        #expect(ScreenCapturer.pixelRows(pixels) == nil)
    }

    @Test func aHashCollisionStillEncodesWhenOnePixelChanges() throws {
        let (c, box) = try capturer()
        c.pixelDigest = { _ in 42 }
        let white = try SecureFieldMaskTests.white()
        try heartbeat(c, white)
        try #require(box.frames.count == 1)
        #expect(c.lastEncoded?.inputs.digest == 42)
        c.lastEncoded?.jpeg = Self.marker

        // Identical active pixels with different row-stride padding still reuse the cached JPEG.
        var paddedBuffer: CVPixelBuffer?
        CVPixelBufferCreate(nil, 160, 120, kCVPixelFormatType_32BGRA,
                            [kCVPixelBufferBytesPerRowAlignmentKey: 512] as CFDictionary, &paddedBuffer)
        let padded = try #require(paddedBuffer)
        let paddedStride = CVPixelBufferGetBytesPerRow(padded)
        try #require(paddedStride > 160 * 4)
        CVPixelBufferLockBaseAddress(padded, [])
        if let base = CVPixelBufferGetBaseAddress(padded) {
            memset(base, 0xAA, paddedStride * 120)
            for y in 0..<120 {
                memset(base.advanced(by: y * paddedStride), 0xFF, 160 * 4)
            }
        }
        CVPixelBufferUnlockBaseAddress(padded, [])
        try heartbeat(c, padded)
        try #require(box.frames.count == 2)
        #expect(box.frames[1].jpeg == Self.marker)

        // With the same constant digest, changing a single pixel in the last row forces a fresh encode.
        let changed = try SecureFieldMaskTests.white()
        CVPixelBufferLockBaseAddress(changed, [])
        if let base = CVPixelBufferGetBaseAddress(changed) {
            let stride = CVPixelBufferGetBytesPerRow(changed)
            let lastRow = base.advanced(by: 119 * stride).assumingMemoryBound(to: UInt32.self)
            lastRow[159] = 0xFF000000
        }
        CVPixelBufferUnlockBaseAddress(changed, [])
        try heartbeat(c, changed)
        try #require(box.frames.count == 3)
        #expect(box.frames[2].jpeg != Self.marker)

        // The cache now stores the changed pixel rows, so repeating that frame reuses it again.
        c.lastEncoded?.jpeg = Self.marker
        try heartbeat(c, changed)
        try #require(box.frames.count == 4)
        #expect(box.frames[3].jpeg == Self.marker)
    }

    private func paddedWhite(padding: UInt8) throws -> CVPixelBuffer {
        var buffer: CVPixelBuffer?
        CVPixelBufferCreate(nil, 160, 120, kCVPixelFormatType_32BGRA,
                            [kCVPixelBufferBytesPerRowAlignmentKey: 512] as CFDictionary, &buffer)
        let pb = try #require(buffer)
        let stride = CVPixelBufferGetBytesPerRow(pb)
        try #require(stride > 160 * 4)
        CVPixelBufferLockBaseAddress(pb, [])
        if let base = CVPixelBufferGetBaseAddress(pb) {
            memset(base, Int32(padding), stride * 120)
            for y in 0..<120 {
                memset(base.advanced(by: y * stride), 0xFF, 160 * 4)
            }
        }
        CVPixelBufferUnlockBaseAddress(pb, [])
        return pb
    }

    @Test func aPaddedBufferChangeBelowTheFirstRowStillEncodesOnAHashCollision() throws {
        let first = try paddedWhite(padding: 0xAA)
        #expect(ScreenCapturer.digest(first) == ScreenCapturer.digest(try SecureFieldMaskTests.white()))

        let (c, box) = try capturer()
        c.pixelDigest = { _ in 42 }
        try heartbeat(c, first)
        try #require(box.frames.count == 1)
        c.lastEncoded?.jpeg = Self.marker

        // Different padding bytes outside width * 4 still reuse the cached JPEG.
        let sameActive = try paddedWhite(padding: 0x55)
        try heartbeat(c, sameActive)
        try #require(box.frames.count == 2)
        #expect(box.frames[1].jpeg == Self.marker)

        // Mutating one pixel in a middle row of a padded buffer forces a fresh encode.
        let changedMiddle = try paddedWhite(padding: 0x55)
        CVPixelBufferLockBaseAddress(changedMiddle, [])
        if let base = CVPixelBufferGetBaseAddress(changedMiddle) {
            let stride = CVPixelBufferGetBytesPerRow(changedMiddle)
            let middleRow = base.advanced(by: 73 * stride).assumingMemoryBound(to: UInt32.self)
            middleRow[91] = 0xFF000000
        }
        CVPixelBufferUnlockBaseAddress(changedMiddle, [])
        #expect(ScreenCapturer.digest(changedMiddle) != ScreenCapturer.digest(first))
        try heartbeat(c, changedMiddle)
        try #require(box.frames.count == 3)
        #expect(box.frames[2].jpeg != Self.marker)

        // The cache refreshes from the padded buffer, so repeating it reuses it again.
        c.lastEncoded?.jpeg = Self.marker
        try heartbeat(c, changedMiddle)
        try #require(box.frames.count == 4)
        #expect(box.frames[3].jpeg == Self.marker)

        // Mutating one pixel in the final row of a padded buffer also forces a fresh encode.
        let changedLast = try paddedWhite(padding: 0x55)
        CVPixelBufferLockBaseAddress(changedLast, [])
        if let base = CVPixelBufferGetBaseAddress(changedLast) {
            let stride = CVPixelBufferGetBytesPerRow(changedLast)
            let middleRow = base.advanced(by: 73 * stride).assumingMemoryBound(to: UInt32.self)
            middleRow[91] = 0xFF000000
            let lastRow = base.advanced(by: 119 * stride).assumingMemoryBound(to: UInt32.self)
            lastRow[159] = 0xFF000000
        }
        CVPixelBufferUnlockBaseAddress(changedLast, [])
        try heartbeat(c, changedLast)
        try #require(box.frames.count == 5)
        #expect(box.frames[4].jpeg != Self.marker)
    }

    @Test func anUnchangedPictureIsNotEncodedAgain() throws {
        for privateMode in [false, true] {
            let (c, box) = try primed(privateMode: privateMode)
            try heartbeat(c)
            try #require(box.frames.count == 2)
            #expect(box.frames[1].jpeg == Self.marker)
            #expect(box.frames[1].windows == box.frames[0].windows)
            #expect(box.frames[1].seq == box.frames[0].seq + 1)
        }
    }

    @Test func aHeldFrameIsNotReplacedByTheLastOne() throws {
        for why in [SecureFieldMask.Hold.noAccess, .focusedUnknown] {
            let (c, box) = try primed()
            box.verdict = .hold(why)
            try heartbeat(c)
            #expect(box.frames.count == 1)
        }
    }

    @Test func aPasswordManagerThatOpensIsHiddenBeforeAnyPixelChanges() throws {
        let (c, box) = try primed()
        box.vaults = [Self.vault]
        try heartbeat(c)
        #expect(box.frames.count == 2)
        let frame = try #require(box.frames.last)
        try #require(frame.jpeg != Self.marker)
        #expect(MaskTests.luma(frame.jpeg).px[Self.inVault] < 10)
    }

    @Test func aMovedPasswordFieldIsMaskedWhereItIsNow() throws {
        let (c, box) = try primed()
        box.verdict = .mask([Self.vault])
        try heartbeat(c)
        #expect(box.frames.count == 2)
        let frame = try #require(box.frames.last)
        try #require(frame.jpeg != Self.marker)
        #expect(MaskTests.luma(frame.jpeg).px[Self.inVault] < 10)
    }

    @Test func anotherAreaOfTheSameSizeIsEncodedAgain() throws {
        let (c, box) = try primed()
        let other = DisplayGeometry(id: 2, x: 0, y: 0, widthPt: 80, heightPt: 60, scale: 2)
        try heartbeat(c, area: other)
        #expect(box.frames.count == 2)
        let frame = try #require(box.frames.last)
        #expect(frame.jpeg != Self.marker && frame.display == other)
    }

    @Test func aChangeTooSmallForTheGateStillArrivesWithTheHeartbeat() throws {
        let (c, box) = try primed()
        let pb = try SecureFieldMaskTests.white()
        CVPixelBufferLockBaseAddress(pb, [])
        CVPixelBufferGetBaseAddress(pb)?.storeBytes(of: 0, as: UInt32.self)  // one pixel
        CVPixelBufferUnlockBaseAddress(pb, [])
        try heartbeat(c, pb)
        #expect(box.frames.count == 2 && box.frames[1].jpeg != Self.marker)
    }

    @Test func privateModeFollowsItsWindowsAndStopsWithItsProcess() throws {
        let (c, box) = try primed(privateMode: true)
        box.windows = [(-200, 50, 30, 30)]
        try heartbeat(c)
        #expect(box.frames.count == 2 && box.frames[1].jpeg != Self.marker)
        box.windows = []  // closed: no window, no frame
        try heartbeat(c)
        #expect(box.frames.count == 2)

        let (d, dbox) = try primed(privateMode: true)
        d.bound?.startSec -= 1  // the pid now belongs to another process
        try heartbeat(d)
        #expect(dbox.frames.count == 1 && d.stopped)
        #expect(dbox.errors == ["capture stopped: the target app exited"])
    }

    @Test func systemStopDiscardsTheCachedPictureAndPendingSnapshot() throws {
        let (c, box) = try QuietStreamTests().capturer(quiet: 2, answer: false)
        c.passwordManagerWindows = { [] }
        try heartbeat(c)
        try #require(c.lastEncoded != nil)
        c.lastSent = -2
        c.quietTick()
        let finish = try #require(box.pending)

        c.streamStopped(NSError(domain: "SCStreamErrorDomain", code: -3815))
        c.queue.sync {}
        #expect(!c.stopped)  // the session must still be able to schedule recovery
        #expect(c.lastEncoded == nil)

        finish(try SecureFieldMaskTests.white())
        c.queue.sync {}
        #expect(!c.snapshotPending)
        #expect(c.framesSeen == 0)
        c.quietTick()
        #expect(box.asked == 1)
        try heartbeat(c)  // even a late callback cannot refill the cache
        #expect(box.frames.count == 1)
        #expect(c.lastEncoded == nil)
    }

    @Test func stopForgetsTheLastFrameOnTheCaptureQueue() throws {
        let (c, _) = try primed()
        c.queue.suspend()
        c.stop()
        let untouched = c.lastEncoded != nil  // the caller's thread left it alone
        c.queue.resume()
        c.queue.sync {}
        #expect(untouched && c.lastEncoded == nil)
    }
}
