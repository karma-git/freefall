import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// v0.4.0 does not speak back. The client claims no voice output, asks Live
/// for no voice, and makes no speaker or player, whatever its settings say.
/// Voice input (push to talk, Live listening) is untouched.
@Suite struct NoVoiceOutputTests {
    final class Box<T> { var value: T; init(_ v: T) { value = v } }

    /// Settings that asked for every kind of voice output before.
    func session(overlay: OverlayController? = nil) -> (ClientSession, Box<[Envelope]>) {
        var cfg = SessionConfig()
        cfg.mode = .dryRun
        cfg.captureEnabled = false
        cfg.inputTap = false
        cfg.speakLive = true
        cfg.speech = SpeechSettings(enabled: true, engine: .openai, voice: "nova")
        cfg.speechKey = { "k" }
        let s = ClientSession(config: cfg, overlay: overlay)
        let sent = Box<[Envelope]>([])
        s.connection.sentTap = { sent.value.append($0) }
        return (s, sent)
    }

    func capabilities(_ create: Envelope) -> [String] {
        guard case .object(let o) = create.data, case .array(let caps) = o["capabilities"] else { return [] }
        return caps.compactMap { if case .string(let c) = $0 { return c } else { return nil } }
    }

    @Test func voiceOutputIsOff() {
        #expect(!Freefall.voiceOutput)
        #expect(!Freefall.capabilities.contains("voice.out"))
    }

    @MainActor @Test(arguments: [false, true])
    func sessionCreateClaimsNoVoiceOut(withOverlay: Bool) throws {
        let (s, sent) = session(overlay: withOverlay ? OverlayController() : nil)
        s.opened()
        let create = try #require(sent.value.first { $0.type == EventType.sessionCreate })
        let caps = capabilities(create)
        #expect(!caps.isEmpty, "session.create lists capabilities")
        #expect(!caps.contains("voice.out"), "\(caps)")
        #expect(caps.contains("live"), "Live stays, in text")
        #expect(caps.contains("say.stream") == withOverlay, "the say bubble still streams with an overlay")
        #expect(!(try create.encoded()).contains("voice.out"))
    }

    @MainActor @Test func noSpeakerAndNoPlayerAreMade() {
        let (s, _) = session(overlay: OverlayController())
        #expect(s.speaker == nil)
        s.setSpeech(SpeechSettings(enabled: true), key: { "k" })  // Settings changed
        #expect(s.speaker == nil)
        // Live state changes and interrupts flush the player: still none made.
        s.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": true, "provider": "fake:x"]))
        s.handle(Envelope(type: EventType.liveActivity, ts: 0, data: ["who": "agent", "active": false, "interrupted": true]))
        s.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": false]))
        #expect(s.voice == nil)
    }

    @MainActor @Test func liveAsksForNoVoice() throws {
        let (s, sent) = session()
        #expect(!s.speakLive)
        s.speakLive = true  // an old Settings switch
        #expect(!s.speakLive)
        s.opened()
        s.handle(Envelope(type: EventType.sessionCreated, ts: 0,
                          data: ["session": "s_fake", "brain": "freefall/0.4", "provider": "fake:demo"]))
        s.startLive(provider: "fake:x")
        let start = try #require(sent.value.first { $0.type == EventType.liveStart })
        let text = try start.encoded()
        #expect(text.contains(#""speak":false"#), "\(text)")
    }

    /// Voice input stays: push to talk still streams PCM and ends with input.audio.end.
    @MainActor @Test func pushToTalkStillSendsTheMicrophone() throws {
        let (s, sent) = session()
        s.opened()
        s.beginTalk()
        let before = s.connection.sentFrames
        s.sendAudio(Data(count: 1920), seq: 1)
        s.sendAudio(Data(count: 1920), seq: 2)
        s.endAudio()
        #expect(s.connection.sentFrames == before + 2)
        #expect(sent.value.contains { $0.type == EventType.inputAudioEnd })
    }

    /// A say line, Live or not, is the bubble and the say event only.
    @MainActor @Test func aSayLineOnlyShowsItsBubble() {
        let overlay = OverlayController()
        let (s, _) = session(overlay: overlay)
        let fake = FakeSpeech()
        s.speaker = fake
        var said: [String] = []
        s.events.say = { said.append($0) }
        s.handle(Envelope(type: EventType.say, ts: 0, data: ["text": "The file is saved."]))
        #expect(overlay.model.bubble?.text == "The file is saved.")
        s.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": true, "provider": "fake:x"]))
        s.handle(Envelope(type: EventType.say, ts: 0, data: ["text": "Live answers in text."]))
        #expect(overlay.model.bubble?.text == "Live answers in text.")
        #expect(said == ["The file is saved.", "Live answers in text."])
        #expect(fake.spoken.isEmpty)
        #expect(s.voice == nil)
    }
}
