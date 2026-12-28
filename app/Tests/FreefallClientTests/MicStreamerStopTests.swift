import AVFoundation
import Foundation
import Testing
@testable import FreefallClient

/// Public #2285: a SIGSEGV on Core Audio's IO thread when the talk key was
/// released. stop() removed the tap before stopping the engine, and the tap
/// callback shared the chunker with stop() with no lock. A fake input stands
/// in for AVAudioEngine: no microphone, tap or permission prompt.
@Suite struct MicStreamerStopTests {
    final class FakeInput: MicInput {
        let lock = NSLock()
        private(set) var calls: [String] = []
        private(set) var taps: [(AVAudioPCMBuffer) -> Void] = []
        var failStart = false
        let format = AVAudioFormat(standardFormatWithSampleRate: 24_000, channels: 1)!

        func record(_ s: String) { lock.lock(); calls.append(s); lock.unlock() }

        func installTap(deviceID: UInt32?, _ onBuffer: @escaping (AVAudioPCMBuffer) -> Void) -> AVAudioFormat {
            record("installTap")
            lock.lock(); taps.append(onBuffer); lock.unlock()
            return format
        }

        func start() throws {
            record("start")
            if failStart { throw NSError(domain: "fake", code: 1) }
        }

        func stop() { record("stop") }
        func removeTap() { record("removeTap") }

        var lastTap: (AVAudioPCMBuffer) -> Void { lock.lock(); defer { lock.unlock() }; return taps.last! }
    }

    /// Thread-safe list of chunk sizes in the order onChunk saw them.
    final class Sizes: @unchecked Sendable {
        private let lock = NSLock()
        private var items: [Int] = []
        func add(_ n: Int) { lock.lock(); items.append(n); lock.unlock() }
        var all: [Int] { lock.lock(); defer { lock.unlock() }; return items }
    }

    /// 1500 frames at 24 kHz: one full 40 ms chunk (1920 bytes) plus a tail.
    func buffer(_ format: AVAudioFormat, frames: AVAudioFrameCount = 1500) throws -> AVAudioPCMBuffer {
        let b = try #require(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames))
        b.frameLength = frames
        let d = try #require(b.floatChannelData)
        for i in 0..<Int(frames) { d[0][i] = 0.25 * sin(2 * .pi * 440 * Float(i) / 24_000) }
        return b
    }

    static let fullChunk = PCMChunker().samplesPerChunk * 2

    /// Only a guard against a hang: each wait ends as soon as its event comes,
    /// so a loaded runner makes these tests slower, never red.
    static let hangGuard: Double = 30

    /// Runs `body` on a thread of its own, as Core Audio runs a tap on its IO
    /// thread. A GCD global queue can wait for a pool thread that a busy
    /// runner frees seconds later.
    static func onOwnThread(_ body: @escaping @Sendable () -> Void) {
        Thread(block: body).start()
    }

    @Test func stopStopsTheEngineBeforeRemovingTheTap() throws {
        let input = FakeInput()
        let mic = MicStreamer(input: input)
        try mic.start()
        mic.stop()
        #expect(input.calls == ["installTap", "start", "stop", "removeTap"])
        #expect(!mic.running)
        mic.stop()  // a second stop is a no-op
        #expect(input.calls.count == 4)
    }

    @Test func aFailedStartRemovesTheTapAndTheNextStartWorks() throws {
        let input = FakeInput()
        input.failStart = true
        let mic = MicStreamer(input: input)
        #expect(throws: (any Error).self) { try mic.start() }
        #expect(input.calls == ["installTap", "start", "removeTap"])
        #expect(!mic.running)
        input.failStart = false
        try mic.start()
        #expect(mic.running)
    }

    /// The release lands while the tap callback is still emitting a chunk.
    /// stop() waits for it, and the tail comes after the chunk, never during.
    @Test func stopWhileATapCallbackIsInFlight() throws {
        let input = FakeInput()
        let mic = MicStreamer(input: input)
        let sizes = Sizes()
        let entered = DispatchSemaphore(value: 0)
        let release = DispatchSemaphore(value: 0)
        let stopped = DispatchSemaphore(value: 0)
        var first = true
        mic.onChunk = { c in
            if first {
                first = false
                entered.signal()
                release.wait()
            }
            sizes.add(c.count)
        }
        try mic.start()
        let tap = input.lastTap
        let buf = try buffer(input.format)
        Self.onOwnThread { tap(buf) }
        #expect(entered.wait(timeout: .now() + Self.hangGuard) == .success)
        Self.onOwnThread {
            mic.stop()
            stopped.signal()
        }
        // stop() waits for the callback to finish before it changes the run;
        // the old code flushed the chunker under its feet.
        #expect(stopped.wait(timeout: .now() + 0.2) == .timedOut)
        release.signal()
        #expect(stopped.wait(timeout: .now() + Self.hangGuard) == .success)
        let got = sizes.all
        #expect(got.first == Self.fullChunk)
        #expect(got.count == 2)
        #expect(got.last.map { $0 > 0 && $0 < Self.fullChunk } == true)
        // A callback Core Audio still had queued emits nothing after stop().
        tap(buf)
        #expect(sizes.all == got)
    }

    /// A short second press: a late callback from the first press must not
    /// leak into the second one.
    @Test func aLateCallbackFromTheEarlierPressIsDropped() throws {
        let input = FakeInput()
        let mic = MicStreamer(input: input)
        let sizes = Sizes()
        mic.onChunk = { sizes.add($0.count) }
        try mic.start()
        let firstTap = input.lastTap
        mic.stop()
        try mic.start()
        let buf = try buffer(input.format)
        firstTap(buf)
        #expect(sizes.all.isEmpty)
        input.lastTap(buf)
        #expect(sizes.all == [Self.fullChunk])
        mic.stop()
        #expect(sizes.all.count == 2)
    }

    /// Many tap callbacks on audio threads while the main thread stops and
    /// restarts: no chunk is emitted after stop() returns.
    @Test func concurrentCallbacksRacingStop() throws {
        let input = FakeInput()
        let mic = MicStreamer(input: input)
        let sizes = Sizes()
        mic.onChunk = { sizes.add($0.count) }
        let buf = try buffer(input.format, frames: 480)
        for _ in 0..<20 {
            try mic.start()
            let tap = input.lastTap
            let group = DispatchGroup()
            for _ in 0..<8 {
                group.enter()
                Self.onOwnThread {
                    for _ in 0..<10 { tap(buf) }
                    group.leave()
                }
            }
            mic.stop()
            let afterStop = sizes.all.count
            #expect(group.wait(timeout: .now() + Self.hangGuard) == .success)
            #expect(sizes.all.count == afterStop)
        }
    }
}
