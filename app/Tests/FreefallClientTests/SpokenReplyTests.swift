import AVFoundation
import Foundation
import Testing
@testable import FreefallClient

/// Spoken replies: the on-device voice renders real audio for a `say` line.
/// Rendered to buffers with AVSpeechSynthesizer.write, never played.
/// FREEFALL_REPLY_WAV=<path> also writes the audio to a WAV there, so a
/// speech-to-text check can compare it with the reply text (README: Voice that stays on your Mac).
@Suite struct SpokenReplyTests {
    static let reply = "I typed hello"

    enum RenderError: Error, Equatable {
        case cancelled
        case timedOut
    }

    enum FinishEvent {
        case finished
        case cancelled
    }

    /// Whether a synthesizer reported its end, and whether it is still held.
    final class EndStatus: @unchecked Sendable {
        let lock = NSLock()
        var ended = false
        var held = false
    }

    /// Reports didFinish and didCancel, and keeps the synthesizer and itself
    /// alive until one of them arrives. render() can return on the first end
    /// signal (on older macOS the trailing empty buffer, before didFinish);
    /// freeing them then crashes when didFinish is delivered on the main queue.
    /// If neither ever arrives they stay held for the life of the test process.
    final class FinishDelegate: NSObject, AVSpeechSynthesizerDelegate, @unchecked Sendable {
        private static let lock = NSLock()
        nonisolated(unsafe) private static var live: [ObjectIdentifier: (AVSpeechSynthesizer, FinishDelegate)] = [:]

        private let onEvent: (FinishEvent) -> Void
        let status = EndStatus()
        init(_ onEvent: @escaping (FinishEvent) -> Void) { self.onEvent = onEvent }

        /// Holds `synth` and this delegate until the synthesizer reports its end.
        func hold(_ synth: AVSpeechSynthesizer) {
            Self.lock.withLock { Self.live[ObjectIdentifier(self)] = (synth, self) }
            status.lock.withLock { status.held = true }
        }

        func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
            onEvent(.finished)
            ended()
        }
        func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
            onEvent(.cancelled)
            ended()
        }

        private func ended() {
            status.lock.withLock { status.ended = true }
            // Release after this callback returns, and after anything the
            // synthesizer queued behind it, never from inside it.
            let id = ObjectIdentifier(self)
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.5) { [status] in
                Self.lock.withLock { _ = Self.live.removeValue(forKey: id) }
                status.lock.withLock { status.held = false }
            }
        }
    }

    private final class Collector: @unchecked Sendable {
        let lock = NSLock()
        let path: String?
        var frames = 0
        var rate = 0.0
        var peak: Float = 0
        var file: AVAudioFile?
        var finished = false
        var continuation: CheckedContinuation<(frames: Int, rate: Double, peak: Float), any Error>?
        /// Set when `finished` is: the result for a continuation stored after the end.
        var result: Result<(frames: Int, rate: Double, peak: Float), any Error>?
        var timer: Task<Void, Never>?
        var stop: (() -> Void)?

        init(path: String?) { self.path = path }

        func handleBuffer(_ buffer: AVAudioBuffer) {
            lock.lock()
            let already = finished
            if !already, let pcm = buffer as? AVAudioPCMBuffer, pcm.frameLength > 0 {
                frames += Int(pcm.frameLength)
                rate = pcm.format.sampleRate
                if let ch = pcm.floatChannelData?[0] {
                    for i in 0..<Int(pcm.frameLength) { peak = max(peak, abs(ch[i])) }
                } else if let ch = pcm.int16ChannelData?[0] {
                    for i in 0..<Int(pcm.frameLength) { peak = max(peak, abs(Float(ch[i]) / 32768)) }
                }
                if let path {
                    if file == nil {
                        file = try? AVAudioFile(
                            forWriting: URL(fileURLWithPath: path),
                            settings: pcm.format.settings,
                            commonFormat: pcm.format.commonFormat,
                            interleaved: pcm.format.isInterleaved
                        )
                    }
                    try? file?.write(from: pcm)
                }
                lock.unlock()
                return
            }
            lock.unlock()
            if !already { complete(.success(())) }  // an empty buffer marks the end on older macOS
        }

        func handleEvent(_ event: FinishEvent) {
            switch event {
            case .finished: complete(.success(()))
            case .cancelled: complete(.failure(RenderError.cancelled))
            }
        }

        func setStop(_ fn: @escaping () -> Void) {
            lock.lock()
            stop = fn
            let stopNow = finished
            lock.unlock()
            if stopNow { fn() }
        }

        func complete(_ outcome: Result<Void, any Error>) {
            lock.lock()
            guard !finished else {
                lock.unlock()
                return
            }
            finished = true
            // Close AVAudioFile before resuming so the WAV header is flushed even
            // if the synthesizer retains the write callback past didFinish.
            file = nil
            let result: Result<(frames: Int, rate: Double, peak: Float), any Error> = outcome.map { (frames, rate, peak) }
            self.result = result
            let cont = continuation
            continuation = nil
            let t = timer
            timer = nil
            let stopFn = outcomeFailure(outcome) ? stop : nil
            lock.unlock()
            t?.cancel()
            stopFn?()
            cont?.resume(with: result)
        }

        /// Stores the continuation, or resumes it at once when the run already
        /// ended (cancelled before the continuation was stored). True: carry on.
        func attach(_ done: CheckedContinuation<(frames: Int, rate: Double, peak: Float), any Error>) -> Bool {
            lock.lock()
            guard finished, let result else {
                continuation = done
                lock.unlock()
                return true
            }
            lock.unlock()
            done.resume(with: result)
            return false
        }

        private func outcomeFailure(_ outcome: Result<Void, any Error>) -> Bool {
            if case .failure = outcome { return true }
            return false
        }
    }

    static func collect(
        to path: String?,
        timeout: Duration = .seconds(10),
        start: (@escaping (AVAudioBuffer) -> Void, @escaping (FinishEvent) -> Void) -> (() -> Void)
    ) async throws -> (frames: Int, rate: Double, peak: Float) {
        let collector = Collector(path: path)
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { done in
                // onCancel runs first when the task is cancelled before this
                // point, and finds no continuation to resume: resume it here.
                guard collector.attach(done) else { return }
                if Task.isCancelled {
                    collector.complete(.failure(CancellationError()))
                    return
                }
                let timer = Task {
                    do {
                        try await Task.sleep(for: timeout)
                        collector.complete(.failure(RenderError.timedOut))
                    } catch {}
                }
                collector.lock.lock()
                let already = collector.finished
                if !already { collector.timer = timer }
                collector.lock.unlock()
                if already {
                    timer.cancel()
                    return
                }
                let stop = start(
                    { collector.handleBuffer($0) },
                    { collector.handleEvent($0) }
                )
                collector.setStop(stop)
            }
        } onCancel: {
            collector.complete(.failure(CancellationError()))
        }
    }

    /// Renders `u` and returns (frames, sample rate, peak 0...1).
    /// The synthesizer and its delegate stay alive past the return, until the
    /// synthesizer reports didFinish or didCancel; `status` reports when.
    static func render(
        _ u: AVSpeechUtterance,
        to path: String?,
        timeout: Duration = .seconds(10),
        status: ((EndStatus) -> Void)? = nil
    ) async throws -> (frames: Int, rate: Double, peak: Float) {
        try await collect(to: path, timeout: timeout) { onBuffer, onEvent in
            // macOS 27.3 fires didFinish without emitting a trailing 0-frame PCM buffer.
            let synth = AVSpeechSynthesizer()
            let d = FinishDelegate(onEvent)
            d.hold(synth)
            status?(d.status)
            synth.delegate = d
            synth.write(u, toBufferCallback: onBuffer)
            return { synth.stopSpeaking(at: .immediate) }
        }
    }

    @Test func onDeviceVoiceRendersTheReply() async throws {
        let speech = SystemSpeech()
        #expect(speech.utterance("   ") == nil)  // a blank line is never spoken
        let u = try #require(speech.utterance("  \(Self.reply)\n"))
        #expect(u.speechString == Self.reply)
        let out = ProcessInfo.processInfo.environment["FREEFALL_REPLY_WAV"]
        let r = try await Self.render(u, to: out)
        #expect(r.rate > 0)
        let seconds = Double(r.frames) / r.rate
        // Three words at normal speed: well under a second is silence or a
        // stub, several seconds a stuck voice.
        #expect(seconds > 0.4 && seconds < 5, "rendered \(seconds) s")
        #expect(r.peak > 0.05, "peak \(r.peak): the audio is not silent")
    }

    @Test func renderKeepsTheSynthesizerAliveUntilItReportsTheEnd() async throws {
        // Runs on every macOS. Before 27.3 the trailing empty buffer ends
        // render() before didFinish arrives; the synthesizer and its delegate
        // must still be alive when it does.
        let u = try #require(SystemSpeech().utterance(Self.reply))
        var status: EndStatus?
        let r = try await Self.render(u, to: nil) { status = $0 }
        #expect(r.frames > 0)
        let s = try #require(status)
        let (endedAtReturn, heldAtReturn) = s.lock.withLock { (s.ended, s.held) }
        #expect(endedAtReturn || heldAtReturn, "released before the synthesizer reported its end")
        #expect(await Self.waitUntil(.seconds(10)) { s.lock.withLock { s.ended } }, "no didFinish or didCancel")
        #expect(await Self.waitUntil(.seconds(5)) { s.lock.withLock { !s.held } }, "still held after the end")
        // Leave time for anything delivered late to a freed object to crash here.
        try await Task.sleep(for: .milliseconds(300))
    }

    private static func pcmBuffer(frames: AVAudioFrameCount, rate: Double = 24_000, sample: Float = 0.25) -> AVAudioPCMBuffer {
        let format = AVAudioFormat(standardFormatWithSampleRate: rate, channels: 1)!
        let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames)!
        buffer.frameLength = frames
        if let ch = buffer.floatChannelData?[0] {
            for i in 0..<Int(frames) { ch[i] = sample }
        }
        return buffer
    }

    @Test func collectFlushesWavBeforeReturnWhenCallbackOutlivesDidFinish() async throws {
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("freefall-reply-flush-\(UUID().uuidString).wav")
        defer { try? FileManager.default.removeItem(at: url) }
        var retainedCallback: ((AVAudioBuffer) -> Void)?
        let r = try await Self.collect(to: url.path) { onBuffer, onEvent in
            retainedCallback = onBuffer
            onBuffer(Self.pcmBuffer(frames: 12_000))
            onEvent(.finished)
            return {}
        }
        #expect(r.frames == 12_000)
        #expect(r.rate == 24_000)
        #expect(abs(r.peak - 0.25) < 0.0001)
        // Reopen immediately while `retainedCallback` is still alive.
        let file = try AVAudioFile(forReading: url)
        #expect(file.length == 12_000)
        withExtendedLifetime(retainedCallback) {}
    }

    @Test func collectIgnoresLateCancelAfterEmptyBuffer() async throws {
        let r = try await Self.collect(to: nil) { onBuffer, onEvent in
            onBuffer(Self.pcmBuffer(frames: 6_000))
            onBuffer(Self.pcmBuffer(frames: 0))
            onEvent(.cancelled)
            return {}
        }
        #expect(r.frames == 6_000)
    }

    @Test func collectThrowsOnCancelWithPartialAudio() async {
        await #expect(throws: RenderError.cancelled) {
            try await Self.collect(to: nil) { onBuffer, onEvent in
                onBuffer(Self.pcmBuffer(frames: 12_000))
                onEvent(.cancelled)
                return {}
            }
        }
    }

    @Test func collectThrowsOnTimeoutAndStopsSynthesizer() async {
        final class Flag: @unchecked Sendable {
            let lock = NSLock()
            var stopped = false
        }
        let flag = Flag()
        await #expect(throws: RenderError.timedOut) {
            try await Self.collect(to: nil, timeout: .milliseconds(50)) { _, _ in
                return { flag.lock.withLock { flag.stopped = true } }
            }
        }
        #expect(flag.lock.withLock { flag.stopped })
    }

    /// Thread-safe flags and result for the cancellation tests.
    private final class Probe: @unchecked Sendable {
        let lock = NSLock()
        var started = false
        var stopped = false
        var outcome: Result<(frames: Int, rate: Double, peak: Float), any Error>?
    }

    private static func outcome(
        _ body: () async throws -> (frames: Int, rate: Double, peak: Float)
    ) async -> Result<(frames: Int, rate: Double, peak: Float), any Error> {
        do { return .success(try await body()) } catch { return .failure(error) }
    }

    /// Polls `cond` until it holds or `limit` passes, so a hung run fails the
    /// test instead of hanging it. True when `cond` held.
    private static func waitUntil(_ limit: Duration = .seconds(5), _ cond: () -> Bool) async -> Bool {
        let clock = ContinuousClock()
        let end = clock.now + limit
        while !cond() {
            if clock.now >= end { return false }
            try? await Task.sleep(for: .milliseconds(5))
        }
        return true
    }

    @Test func collectThrowsOnTaskCancellationAndStopsSynthesizer() async {
        let probe = Probe()
        let task = Task {
            let r = await Self.outcome { try await Self.collect(to: nil, timeout: .seconds(30)) { _, _ in
                probe.lock.withLock { probe.started = true }
                return { probe.lock.withLock { probe.stopped = true } }
            } }
            probe.lock.withLock { probe.outcome = r }
        }
        // Cancel once the run is under way (not after a fixed sleep, which can
        // land before the continuation is stored).
        #expect(await Self.waitUntil { probe.lock.withLock { probe.started } })
        task.cancel()
        #expect(await Self.waitUntil { probe.lock.withLock { probe.outcome != nil } }, "collect did not return after cancel")
        let outcome = probe.lock.withLock { probe.outcome }
        #expect(throws: CancellationError.self) { try outcome?.get() }
        #expect(probe.lock.withLock { probe.stopped })
    }

    @Test func collectThrowsAtOnceWhenCancelledBeforeTheContinuationIsStored() async {
        let probe = Probe()
        let task = Task {
            // Cancelled before collect: onCancel runs before the continuation exists.
            withUnsafeCurrentTask { $0?.cancel() }
            let r = await Self.outcome { try await Self.collect(to: nil, timeout: .seconds(30)) { _, _ in
                probe.lock.withLock { probe.started = true }
                return {}
            } }
            probe.lock.withLock { probe.outcome = r }
        }
        // Well under the 30 s time limit: it must not wait for the timer.
        #expect(await Self.waitUntil { probe.lock.withLock { probe.outcome != nil } }, "collect hung when cancelled before it started")
        let outcome = probe.lock.withLock { probe.outcome }
        #expect(throws: CancellationError.self) { try outcome?.get() }
        #expect(!probe.lock.withLock { probe.started }, "the synthesizer started after cancel")
        _ = task
    }
}
