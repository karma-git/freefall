import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Records what it was asked to say; never makes a sound.
final class FakeSpeech: SpeechEngine {
    let name = "fake"
    var spoken: [String] = []
    var stops = 0
    func speak(_ text: String) { spoken.append(text) }
    func stop() { stops += 1 }
}

/// Records streamed PCM chunks; never makes a sound.
final class FakeSink: PCMSink {
    private let lock = NSLock()
    private var _chunks: [Data] = []
    private var _flushes = 0
    var chunks: [Data] { lock.lock(); defer { lock.unlock() }; return _chunks }
    var flushes: Int { lock.lock(); defer { lock.unlock() }; return _flushes }
    func play(_ pcm: Data) { lock.lock(); _chunks.append(pcm); lock.unlock() }
    func flush() { lock.lock(); _flushes += 1; lock.unlock() }
}

/// Everything offline: no capture, no microphone, no sound, no posted events.
@Suite struct GuideTests {
    static let acting: [Command] = [
        .move(x: 5, y: 5), .click(x: 5, y: 5, button: .left, count: 1), .click(x: 5, y: 5, button: .right, count: 2),
        .double(x: 5, y: 5), .drag(x1: 1, y1: 1, x2: 9, y2: 9), .scroll(x: 5, y: 5, dx: 0, dy: 40), .type(text: "hello"),
        .press(keys: ["return"]), .press(keys: ["cmd", "a"]), .hold(key: "shift"), .release(key: "shift"), .release(key: "all"),
        .holdMouse(button: .left), .releaseMouse, .pressElement(n: 1), .typeElement(n: 1, text: "Jev"), .focusElement(n: 1),
        .open(target: "Safari"),
    ]
    let m = Mapping(shotW: 1000, shotH: 500, display: DisplayGeometry(id: 1, x: 100, y: 50, widthPt: 500, heightPt: 250, scale: 2))

    // MARK: Guide never acts

    @Test func everyActingCommandIsRefusedInGuideMode() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .guide, targetApp: "FixtureApp", poster: poster)
        for c in Self.acting {
            let out = ex.execute(c, mapping: m)
            #expect(!out.ok && out.error == Executor.guideRefusal && out.planned.isEmpty, "\(c)")
        }
        // Element lines are refused before any target lookup or AX read.
        let snap = ElementSnapshot(role: "AXButton", name: "Send", frame: [0, 0, 10, 10], enabled: true, pid: 1)
        for c: Command in [.pressElement(n: 1), .typeElement(n: 1, text: "x"), .focusElement(n: 1)] {
            let out = ex.executeElement(c, node: AXNode.application(pid: 1), expected: snap, mapping: m)
            #expect(!out.ok && out.error == Executor.guideRefusal, "\(c)")
        }
        #expect(poster.log.isEmpty && ex.postedCount == 0 && ex.held.isEmpty)
        // A Guide executor without an injected poster never gets one that reaches the OS.
        #expect(Executor(mode: .guide).poster is RecordingPoster)
        #expect(Executor(mode: .guide).inputBackend == "none")
    }

    /// `open` posts no OS events but opens an app: Guide must refuse it
    /// before the executor's open path, so performOpen never runs.
    @Test func guideNeverOpensAnApp() {
        #expect(CommandParser.parse(#"open "Safari""#)?.command == .open(target: "Safari"))
        #expect(Command.open(target: "Safari").isGuideSafe == false)
        for target: String? in [nil, "Safari"] {  // with and without a target app
            let ex = Executor(mode: .guide, targetApp: target, poster: RecordingPoster())
            var resolved = 0, opened = 0
            ex.resolveOpen = { _ in resolved += 1; return .app(path: "/Applications/Safari.app") }
            ex.performOpen = { _, _ in opened += 1; return nil }
            let out = ex.execute(.open(target: "Safari"), mapping: m)
            #expect(!out.ok && out.error == Executor.guideRefusal && out.via == "none")
            #expect(ex.open("Safari").error == Executor.guideRefusal)  // the open path refuses on its own too
            #expect(opened == 0 && resolved == 0 && ex.postedCount == 0)
        }
        // The same executor in Background does reach performOpen (the stubs are live).
        let bg = Executor(mode: .background, poster: RecordingPoster())
        var opened = 0
        bg.resolveOpen = { _ in .app(path: "/Applications/Safari.app") }
        bg.performOpen = { _, _ in opened += 1; return nil }
        #expect(bg.execute(.open(target: "Safari"), mapping: m).ok && opened == 1)
    }

    @Test func showingCommandsRunInGuideAndPostNothing() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .guide, poster: poster)
        let show: [Command] = [.say(text: "hi"), .pointAt(x: 500, y: 250, label: "Here"), .draw(DrawSpec(shape: .circle, nums: [10, 10, 5])),
                               .draw(DrawSpec(shape: .arrow, nums: [0, 0, 9, 9])), .draw(DrawSpec(shape: .highlight, nums: [1, 1, 9, 9])),
                               .draw(DrawSpec(shape: .pen, nums: [1, 1, 9, 9])), .draw(DrawSpec(shape: .answer, text: "Hi")),
                               .clearInk, .note(text: "x"),
                               .wait(ms: 0), .inspect(x: 0, y: 0, w: 10, h: 10)]
        for c in show { #expect(ex.execute(c, mapping: m).ok, "\(c)") }
        let p = ex.execute(.pointAt(x: 500, y: 250, label: "Here"), mapping: m)
        #expect(p.via == "overlay" && p.cursor == CGPoint(x: 350.3, y: 175.3))
        #expect(poster.log.isEmpty && ex.postedCount == 0)
    }

    @MainActor @Test func guideSessionRefusesAClickLineFromTheWire() async {
        var cfg = SessionConfig()
        cfg.mode = .guide
        let s = ClientSession(config: cfg)
        s.latest = m
        var done: [(String, ExecOutcome)] = []
        var marks: [GuideMark] = []
        s.events.commandDone = { c, out in done.append((c.line, out)) }
        s.events.guide = { marks.append($0) }
        s.queue = [WireCommand(cmdID: "c1", line: "click 500 250", mode: "guide"),
                   WireCommand(cmdID: "c2", line: #"point 500 250 "Search""#, mode: "guide")]
        s.pump()  // the click runs on the executor queue; its refusal comes back on main
        await waitUntil { done.count == 2 }  // then the point line runs
        #expect(done.count == 2 && done[0].0 == "click 500 250" && done[0].1.error == Executor.guideRefusal)
        #expect(done[1].1.ok && done[1].1.via == "overlay")
        #expect(marks == [GuideMark(kind: "point", point: CGPoint(x: 350.3, y: 175.3), rect: CGRect(x: 350.3, y: 175.3, width: 0, height: 0),
                                    label: "Search")])
        #expect(s.executor.postedCount == 0)
        // A line for another mode is not run by a Guide session.
        s.queue = [WireCommand(cmdID: "c3", line: "click 1 1", mode: "background")]
        s.pump()
        #expect(done.last?.1.error == "mode_unavailable")
        #expect(!cfg.interruptsOnInput)  // the user's own clicks never stop a Guide answer
    }

    // MARK: Overlay marks and the companion

    @Test func marksUseTheFrameMapping() {
        func near(_ a: CGRect?, _ b: CGRect) -> Bool {
            guard let a else { return false }
            return abs(a.minX - b.minX) < 0.01 && abs(a.minY - b.minY) < 0.01 && abs(a.width - b.width) < 0.01 && abs(a.height - b.height) < 0.01
        }
        let circle = ClientSession.mark(for: .draw(DrawSpec(shape: .circle, nums: [500, 250, 100])), mapping: m)
        #expect(near(circle?.rect, CGRect(x: 300.3, y: 125.3, width: 100, height: 100)))  // 100 px = 50 pt at 2 px/pt
        let arrow = ClientSession.mark(for: .draw(DrawSpec(shape: .arrow, nums: [0, 0, 999, 499])), mapping: m)
        #expect(arrow?.point == CGPoint(x: 599.8, y: 299.8))
        let hl = ClientSession.mark(for: .draw(DrawSpec(shape: .highlight, nums: [0, 0, 1000, 500])), mapping: m)
        #expect(hl?.rect.map { abs($0.width - 500) < 0.2 && abs($0.height - 250) < 0.2 && abs($0.minX - 100) < 0.2 } == true)
        // `point #N` lands on the element's frame, read again on the client.
        let area = CGRect(x: 200, y: 100, width: 80, height: 20)
        let el = ClientSession.mark(for: .pointElement(n: 1, label: "Search"), mapping: m, area: area, at: CGPoint(x: 240, y: 110))
        #expect(el == GuideMark(kind: "point", point: CGPoint(x: 240, y: 110), rect: area, label: "Search"))
        #expect(ClientSession.mark(for: .clearInk, mapping: nil)?.kind == "clear")
        #expect(ClientSession.mark(for: .click(x: 1, y: 1, button: .left, count: 1), mapping: m) == nil)
    }

    @Test func companionLandsHoldsAndInkFades() {
        let b = BuddyModel()
        let target = CGPoint(x: 640, y: 300)
        b.point(to: target, hold: 3)
        let t0 = BuddyModel.now
        b.advance(pointer: .zero, now: t0 + 1.3)  // the flight is over
        #expect(abs(b.pose.tip.x - 640) < 0.5 && abs(b.pose.tip.y - 300) < 0.5)
        b.advance(pointer: .zero, now: t0 + 2.5)  // held: does not follow the pointer to 0,0
        #expect(abs(b.pose.tip.x - 640) < 0.5)
        b.draw(.init(shape: "label", rect: CGRect(origin: target, size: .zero), color: .blue, until: t0 + 6, text: "Search"))
        b.draw(.init(shape: "circle", rect: CGRect(x: 0, y: 0, width: 10, height: 10), color: .blue, until: t0 + 6,
                     clip: [CGRect(x: 0, y: 0, width: 5, height: 5)]))
        #expect(b.ink.count == 2 && b.ink[0].text == "Search")
        #expect(b.ink[0].opacity(at: t0 + 1) == 1 && b.ink[0].opacity(at: t0 + 5.6) < 1 && b.ink[0].opacity(at: t0 + 6) == 0)
        b.advance(pointer: .zero, now: t0 + 6.1)
        #expect(b.ink.isEmpty)  // faded out and gone
        b.draw(.init(shape: "circle", rect: .zero, color: .blue, until: t0 + 60))
        b.clearInk()
        #expect(b.ink.isEmpty && b.holdUntil == nil)
    }

    @MainActor @Test func escapeClearsInkAndStopsSpeech() {
        let s = ClientSession(config: SessionConfig())
        let fake = FakeSpeech()
        s.speaker = fake
        s.escapePressed()
        #expect(fake.stops == 1)
        // One Esc from the user (not ours) reaches onEscape; our own does not.
        let tap = UserInputTap(clock: SessionClock())
        var escapes = 0
        tap.onEscape = { escapes += 1 }
        tap.handle(ObservedInput(kind: .keyDown, keyCode: 53, userData: 0, time: 1))
        tap.handle(ObservedInput(kind: .keyDown, keyCode: 53, userData: Freefall.eventTag, time: 3))
        tap.handle(ObservedInput(kind: .keyDown, keyCode: 0, userData: 0, time: 5))
        #expect(escapes == 1)
    }

    // MARK: Spoken replies

    func sayEnvelope(_ text: String) -> Envelope { Envelope(type: EventType.say, ts: 0, data: ["text": .string(text)]) }

    /// v0.4.0 does not speak back: a say line, in every mode, only shows its bubble.
    @MainActor @Test func sayLinesOnlyShowTheirBubble() {
        #expect(!Freefall.voiceOutput)
        for mode: InputMode in [.dryRun, .background, .guide] {
            var cfg = SessionConfig()
            cfg.mode = mode
            cfg.speech = SpeechSettings(enabled: true, engine: .openai)  // spoken replies asked for, with a key
            var keyReads = 0
            cfg.speechKey = { keyReads += 1; return "k" }
            let overlay = OverlayController()  // never shown
            let s = ClientSession(config: cfg, overlay: overlay)
            #expect(s.speaker == nil, "no speaker is made, mode \(mode)")
            let fake = FakeSpeech()
            s.speaker = fake  // even one put in place is never used
            var said: [String] = []
            s.events.say = { said.append($0) }
            s.handle(sayEnvelope("Search is the field at the top."))
            #expect(overlay.model.bubble?.text == "Search is the field at the top.", "mode \(mode)")
            s.handle(sayEnvelope("Then press Search."))
            #expect(overlay.model.bubble?.text == "Then press Search.", "mode \(mode)")
            #expect(said == ["Search is the field at the top.", "Then press Search."], "mode \(mode)")
            #expect(fake.spoken.isEmpty, "mode \(mode)")
            #expect(keyReads == 0, "the OpenAI key is never read for a voice, mode \(mode)")
            #expect(s.capabilities.contains("say.stream"), "the bubble still streams, mode \(mode)")
        }
    }

    /// The speech engines themselves, used only when `Freefall.voiceOutput` is on.
    @MainActor @Test func speechEnginesForSettings() {
        // Voice off, and default settings (spoken replies are opt-in): no engine at all.
        #expect(Speech.make(SpeechSettings(enabled: false), openAIKey: { "k" }) == nil)
        #expect(Speech.make(SpeechSettings(), openAIKey: { "k" }) == nil)
        #expect(!SpeechSettings().enabled)
        // Turned on: the on-device voice, or the cloud voice with a key.
        #expect(Speech.make(SpeechSettings(enabled: true), openAIKey: { "k" }) is SystemSpeech)
        #expect(Speech.make(SpeechSettings(enabled: true, engine: .openai), openAIKey: { "  " }) is SystemSpeech)
        #expect(Speech.make(SpeechSettings(enabled: true, engine: .openai, voice: "nova"), openAIKey: { "k" }) is OpenAISpeech)
        // freefall-client and other configs without speech stay silent.
        #expect(ClientSession(config: SessionConfig()).speaker == nil)
    }

    @MainActor @Test func liveSessionsDoNotDoubleSpeak() throws {
        let s = ClientSession(config: SessionConfig())
        let fake = FakeSpeech()
        s.speaker = fake
        s.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": true, "provider": "fake:x"]))
        s.handle(sayEnvelope("live talks itself"))
        #expect(fake.spoken.isEmpty)
    }

    // MARK: Cloud voice, streamed

    /// A fetch that yields `chunks` one by one, waiting `gap` between them.
    /// With `open`, it holds everything after the first chunk until the test
    /// sets `open.value`: the test sees the stream half done on any runner.
    static func slowFetch(_ chunks: [Data], gap: UInt64 = 40_000_000, requests: Box<[URLRequest]>,
                          open: Box<Bool>? = nil) -> OpenAISpeech.Fetch {
        { req in
            requests.value.append(req)
            return AsyncThrowingStream { c in
                let t = Task {
                    for (i, ch) in chunks.enumerated() {
                        try? await Task.sleep(nanoseconds: gap)
                        if i > 0, let open {
                            while !open.value && !Task.isCancelled { try? await Task.sleep(nanoseconds: 5_000_000) }
                        }
                        if Task.isCancelled { break }
                        c.yield(ch)
                    }
                    c.finish()
                }
                c.onTermination = { _ in t.cancel() }
            }
        }
    }

    final class Box<T> { var value: T; init(_ v: T) { value = v } }

    /// Only a guard against a hang: it ends as soon as `cond` holds, so a
    /// loaded runner makes a test slower, never red.
    func waitUntil(_ cond: () -> Bool, timeout: Double = GuideTests.lineEndTimeout) async {
        let end = Date().addingTimeInterval(timeout)
        while !cond() && Date() < end { try? await Task.sleep(nanoseconds: 10_000_000) }
    }

    /// Only a guard against a hang: the stop tests wait for the line to end,
    /// never for a fixed time, so a loaded runner just makes them slower.
    static let lineEndTimeout: Double = 30

    /// Called from a sink holding a chunk: blocks until `stop` has ended
    /// `line`, and returns whether it did before `lineEndTimeout`.
    static func holdUntilEnded(_ tts: OpenAISpeech?, line: Int) -> Bool {
        let end = Date().addingTimeInterval(lineEndTimeout)
        while tts?.current(line) ?? true {
            if Date() >= end { return false }
            Thread.sleep(forTimeInterval: 0.002)
        }
        return true
    }

    /// Runs the stop side of a stop test on a thread of its own. The held
    /// sink blocks the worker's thread until `stop` has run; queued on a GCD
    /// global queue instead, `stop` can wait for a pool thread that a busy
    /// runner only frees once the hold gives up.
    static func onOwnThread(_ body: @escaping @Sendable () -> Void) {
        Thread(block: body).start()
    }

    @Test func cloudVoiceStreamsAndStartsOnTheFirstChunk() async throws {
        let sink = FakeSink()
        let reqs = Box<[URLRequest]>([])
        let open = Box(false)
        let chunk = Data(repeating: 1, count: 4_800)
        let tts = OpenAISpeech(key: "sk-test-123", voice: "nova", rate: 0.5, sink: sink,
                               fetch: Self.slowFetch([chunk, chunk, chunk, Data([1, 2, 3])], requests: reqs, open: open))
        tts.speak("Search is at the top.")
        await waitUntil { !sink.chunks.isEmpty }
        // Playing before the stream is done: the fetch holds the rest until
        // `open`, so only the first chunk so far, however slow the runner.
        #expect(sink.chunks.count < 4)
        open.value = true
        await waitUntil { sink.chunks.count == 4 }
        #expect(sink.chunks.map(\.count) == [4_800, 4_800, 4_800, 2])  // the odd tail byte is dropped
        let req = try #require(reqs.value.first)
        #expect(req.url == OpenAISpeech.endpoint && req.httpMethod == "POST")
        #expect(req.value(forHTTPHeaderField: "Authorization") == "Bearer sk-test-123")
        let body = try JSONSerialization.jsonObject(with: try #require(req.httpBody)) as? [String: Any]
        #expect(body?["model"] as? String == OpenAISpeech.model && body?["voice"] as? String == "nova")
        #expect(body?["response_format"] as? String == "pcm" && body?["input"] as? String == "Search is at the top.")
        #expect(body?["speed"] as? Double == 1.0)
    }

    /// Stop lands while the first chunk is still being handed to the player,
    /// and a new line starts at once: the old chunk finishes before the flush,
    /// the new line plays after it, and nothing else of the old line plays.
    @Test func stopDuringPlaybackNeverMixesInTheOldLine() async {
        final class SlowSink: PCMSink {
            let entered = DispatchSemaphore(value: 0)
            weak var tts: OpenAISpeech?
            private let lock = NSLock()
            private var log: [String] = []
            private var held = false
            var events: [String] { lock.lock(); defer { lock.unlock() }; return log }
            private func add(_ e: String) { lock.lock(); log.append(e); lock.unlock() }
            func play(_ pcm: Data) {
                lock.lock(); let first = !held; held = true; lock.unlock()
                if first {
                    // Hold the first chunk until `stop` has ended the line, so
                    // the second old chunk cannot reach the sink first.
                    entered.signal()
                    _ = GuideTests.holdUntilEnded(tts, line: 0)
                }
                add("play \(pcm.first ?? 0)")
            }
            func flush() { add("flush") }
        }
        let sink = SlowSink()
        let tts = OpenAISpeech(key: "k", sink: sink, fetch: { req in
            let body = String(decoding: req.httpBody ?? Data(), as: UTF8.self)
            // Two chunks of the old line in one piece, one of the new.
            let pcm = body.contains("old") ? Data(repeating: 1, count: 9_600) : Data(repeating: 2, count: 4_800)
            return AsyncThrowingStream { $0.yield(pcm); $0.finish() }
        })
        sink.tts = tts
        tts.speak("old")
        await withCheckedContinuation { (done: CheckedContinuation<Void, Never>) in
            GuideTests.onOwnThread {
                sink.entered.wait()
                tts.stop()
                tts.speak("new")
                done.resume()
            }
        }
        await waitUntil({ sink.events.contains("play 2") }, timeout: Self.lineEndTimeout)
        try? await Task.sleep(nanoseconds: 300_000_000)
        #expect(sink.events == ["play 1", "flush", "play 2"])
    }

    /// `stop` ends the line before it waits for the chunk still in the sink.
    /// Ended only once that chunk was done, the worker could take the output
    /// lock again first (NSLock is not fair) and play one more old chunk.
    @Test func stopEndsTheLineWhileAChunkIsStillPlaying() async {
        final class HeldSink: PCMSink {
            let entered = DispatchSemaphore(value: 0)
            weak var tts: OpenAISpeech?
            private let lock = NSLock()
            private var log: [String] = []
            private var ended: Bool?
            var events: [String] { lock.lock(); defer { lock.unlock() }; return log }
            var endedWhilePlaying: Bool? { lock.lock(); defer { lock.unlock() }; return ended }
            func play(_ pcm: Data) {
                let first = events.isEmpty
                if first {
                    entered.signal()
                    // `stop` waits for this chunk, so the line ends here only
                    // if `stop` ends it before it waits.
                    let ended = GuideTests.holdUntilEnded(tts, line: 0)
                    lock.lock(); self.ended = ended; lock.unlock()
                }
                lock.lock(); log.append("play \(pcm.first ?? 0)"); lock.unlock()
            }
            func flush() { lock.lock(); log.append("flush"); lock.unlock() }
        }
        let sink = HeldSink()
        let tts = OpenAISpeech(key: "k", sink: sink, fetch: { _ in
            AsyncThrowingStream { $0.yield(Data(repeating: 1, count: 9_600)); $0.finish() }
        })
        sink.tts = tts
        tts.speak("old")
        await withCheckedContinuation { (done: CheckedContinuation<Void, Never>) in
            GuideTests.onOwnThread {
                sink.entered.wait()
                tts.stop()
                done.resume()
            }
        }
        try? await Task.sleep(nanoseconds: 200_000_000)
        #expect(sink.endedWhilePlaying == true)
        #expect(sink.events == ["play 1", "flush"])
    }

    @Test func stopCancelsCloudPlayback() async {
        let sink = FakeSink()
        let reqs = Box<[URLRequest]>([])
        let chunk = Data(repeating: 1, count: 4_800)
        let tts = OpenAISpeech(key: "k", sink: sink, fetch: Self.slowFetch(Array(repeating: chunk, count: 20), requests: reqs))
        tts.speak("one long line")
        tts.speak("a second line that must never play")
        await waitUntil { !sink.chunks.isEmpty }
        tts.stop()
        let played = sink.chunks.count
        try? await Task.sleep(nanoseconds: 300_000_000)
        #expect(sink.chunks.count == played && played < 20)  // nothing more after stop
        #expect(sink.flushes == 1)  // what was scheduled is dropped
        #expect(reqs.value.count == 1)  // the queued line was never fetched
        // It speaks again after a stop.
        tts.speak("again")
        await waitUntil { reqs.value.count == 2 }
        #expect(reqs.value.count == 2)
        tts.stop()
    }

    @Test func cloudErrorsFallBackAndNeverShowTheKey() async {
        let fallback = FakeSpeech()
        let errors = Box<[String]>([])
        let tts = OpenAISpeech(key: "sk-secret-999", sink: FakeSink(), fallback: fallback, fetch: { _ in
            AsyncThrowingStream { $0.finish(throwing: OpenAISpeech.FetchError.status(401)) }
        })
        tts.onError = { errors.value.append($0) }
        tts.speak("hello")
        await waitUntil { !fallback.spoken.isEmpty }
        #expect(fallback.spoken == ["hello"])
        #expect(errors.value.first?.contains("HTTP 401") == true)
        #expect(!errors.value.joined().contains("sk-secret"))
    }
}
