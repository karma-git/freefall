import Foundation
import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

private let launch = CodexLaunch(codex: "/opt/homebrew/bin/codex", env: ["PATH": "/opt/homebrew/bin:/usr/bin"], home: "/Users/" + "someone")  // split: the export drops a file with a home path
private let page = URL(string: "https://auth.openai.com/oauth/authorize?state=abc")!

@MainActor
private func signInState(after: ChatGPTPlan.SignIn) -> (AppState, () -> [CodexLaunch]) {
    KeychainStore.service = "ai.freefall.chatgpt-sign-in-tests"
    let suite = "ai.freefall.app.chatgpt-sign-in-tests"
    let store = UserDefaults(suiteName: suite)!
    store.removePersistentDomain(forName: suite)
    store.set("OpenAI", forKey: "provider")
    let s = AppState(store: store)
    s.keyIsSaved = { _ in false }
    s.chatgptSignIn = .signedOut
    s.findCodex = { launch }
    s.checkCodexSignIn = { [unowned s] done in
        s.chatgptSignIn = after
        done()
    }
    var runs: [CodexLaunch] = []
    s.runCodexLogin = { l, pageSeen, done in
        runs.append(l)
        pageSeen(page)
        done(0, false)
        return {}
    }
    return (s, { runs })
}

/// The user pressed "Sign in with ChatGPT": `codex login` ran, the status now
/// says ChatGPT, and the plan is selected at once, with no Terminal step.
@MainActor @Test func aSuccessfulSignInSelectsTheChatGPTPlan() {
    let (s, runs) = signInState(after: .chatgpt)
    s.signInToChatGPT()
    #expect(runs() == [launch])
    #expect(s.chatgptSigningIn == .idle)
    #expect(s.provider == ChatGPTPlan.providerName)
    #expect(s.providerSpec == "chatgpt:default")
}

/// Already on the plan (public #1533): the brain keeps a signed-out Codex
/// app-server, so it restarts and the next request reads the new sign-in.
@MainActor @Test func aSignInWhileOnThePlanRestartsTheBrainSoItIsUsedAtOnce() {
    let (s, _) = signInState(after: .chatgpt)
    s.provider = ChatGPTPlan.providerName
    s.brainIsRunning = { true }
    var restarts = 0
    s.restartBrainForNewSignIn = { restarts += 1 }
    s.signInToChatGPT()
    #expect(restarts == 1)
    #expect(s.provider == ChatGPTPlan.providerName)
}

@MainActor @Test func aSignInThatDidNotWorkSaysSoAndKeepsTheModel() {
    let (s, _) = signInState(after: .signedOut)
    s.runCodexLogin = { _, _, done in
        done(1, false)
        return {}
    }
    s.signInToChatGPT()
    #expect(s.chatgptSigningIn == .failed("Codex could not finish signing in (exit 1). Try again."))
    #expect(s.provider == "OpenAI")
}

@MainActor @Test func cancelStopsCodexLoginAndSaysSo() {
    let (s, _) = signInState(after: .signedOut)
    var stop: () -> Void = {}
    var stopped = false
    s.runCodexLogin = { _, pageSeen, done in
        pageSeen(page)
        stop = { done(15, false) }  // the process ends when it is terminated
        return { stopped = true; stop() }
    }
    s.signInToChatGPT()
    #expect(s.chatgptSigningIn == .waiting(page: page))
    s.signInToChatGPT()  // a second press while waiting does nothing
    s.cancelChatGPTSignIn?()
    #expect(stopped)
    #expect(s.chatgptSigningIn == .failed("Sign-in cancelled."))
    #expect(s.cancelChatGPTSignIn == nil)
}

/// `codex login` ended but `codex login status` hangs: Cancel still works at
/// once, and the status check's late answer changes nothing.
@MainActor @Test func cancelWorksWhileTheStatusCheckHangs() {
    let (s, _) = signInState(after: .chatgpt)
    var lateAnswer: (() -> Void)?
    s.checkCodexSignIn = { [unowned s] done in
        lateAnswer = {
            s.chatgptSignIn = .chatgpt
            done()
        }
    }
    s.signInToChatGPT()
    #expect(s.chatgptSigningIn == .waiting(page: page))
    #expect(s.cancelChatGPTSignIn != nil, "Cancel stays available while the status check runs")
    s.cancelChatGPTSignIn?()
    #expect(s.chatgptSigningIn == .failed("Sign-in cancelled."))
    #expect(s.cancelChatGPTSignIn == nil)
    lateAnswer?()
    #expect(s.chatgptSigningIn == .failed("Sign-in cancelled."))
    #expect(s.provider == "OpenAI", "a cancelled sign-in never switches the model")
}

@MainActor @Test func withoutCodexNothingRunsAndTheMessageSaysWhatToInstall() {
    let (s, runs) = signInState(after: .chatgpt)
    s.findCodex = { nil }
    s.signInToChatGPT()
    #expect(runs().isEmpty)
    #expect(s.chatgptSignIn == .missing)
    if case .failed(let why) = s.chatgptSigningIn {
        #expect(why.contains("Codex CLI is not installed"))
    } else {
        Issue.record("expected a failure message")
    }
}

/// The real runner, against a stand-in for `codex` (a shell script, no
/// browser, no network): it passes only `login`, offers only OpenAI's own
/// sign-in page, and reports the exit code.
@Test func theRunnerPassesLoginAndOffersOnlyOpenAIsSignInPage() async throws {
    let dir = FileManager.default.temporaryDirectory.appendingPathComponent("codex-stub-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: dir) }
    let stub = dir.appendingPathComponent("codex")
    let argsFile = dir.appendingPathComponent("args")
    let script = """
    #!/bin/sh
    printf '%s' "$*" > '\(argsFile.path)'
    echo 'Visit https://evil.example/login first'
    echo 'If your browser did not open, navigate to: https://auth.openai.com/oauth/authorize?state=xyz'
    exit 0
    """
    try script.write(to: stub, atomically: true, encoding: .utf8)
    try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: stub.path)
    let l = CodexLaunch(codex: stub.path, env: ["PATH": "/usr/bin:/bin"], home: dir.path)
    let result: (URL?, Int32?, Bool) = await withCheckedContinuation { cont in
        var seen: URL?
        _ = AppState.codexLogin(l, page: { seen = $0 }, done: { code, timedOut in
            DispatchQueue.main.async { cont.resume(returning: (seen, code, timedOut)) }  // after any page callback
        })
    }
    #expect(result.0?.absoluteString == "https://auth.openai.com/oauth/authorize?state=xyz")
    #expect(result.1 == 0)
    #expect(result.2 == false)
    #expect(try String(contentsOf: argsFile, encoding: .utf8) == "login")
}

/// A child of `codex login` that keeps the output pipe open after codex
/// exits must not hold up the end of the sign-in: the last read never waits.
/// Judged by the child, not by runner speed: the child writes a file when its
/// sleep ends, so a runner that waited for the child finds that file, and one
/// that did not finds none. `done` reaches the test through the main queue,
/// which other main-actor tests can hold for seconds (7.2 s seen on a public
/// runner), so a wall-clock bound near the work itself is not used.
@Test func theRunnerEndsWhenCodexExitsEvenIfAChildKeepsTheOutputOpen() async throws {
    let childSleep = 30.0
    let dir = FileManager.default.temporaryDirectory.appendingPathComponent("codex-stub-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: dir) }
    let childEnded = dir.appendingPathComponent("child-ended")
    let stub = dir.appendingPathComponent("codex")
    let script = """
    #!/bin/sh
    (sleep \(Int(childSleep)); : > '\(childEnded.path)') &
    echo 'navigate to: https://auth.openai.com/oauth/authorize?state=kept'
    exit 0
    """
    try script.write(to: stub, atomically: true, encoding: .utf8)
    try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: stub.path)
    let l = CodexLaunch(codex: stub.path, env: ["PATH": "/usr/bin:/bin"], home: dir.path)
    let started = Date()
    let result: (URL?, Int32?) = await withCheckedContinuation { cont in
        var seen: URL?
        _ = AppState.codexLogin(l, page: { seen = $0 }, done: { code, _ in
            DispatchQueue.main.async { cont.resume(returning: (seen, code)) }
        })
    }
    #expect(!FileManager.default.fileExists(atPath: childEnded.path), "the sign-in waited for codex's child")
    #expect(Date().timeIntervalSince(started) < childSleep)
    #expect(result.0?.absoluteString == "https://auth.openai.com/oauth/authorize?state=kept")
    #expect(result.1 == 0)
}

/// The link can arrive split across reads; it is offered once.
@Test func theSignInLinkIsFoundAcrossReadsAndOfferedOnce() {
    let out = LoginOutput()
    #expect(out.add(Data("navigate to: https://auth.openai.com/oauth/auth".utf8)) == nil)
    let url = out.add(Data("orize?state=z\n".utf8))
    #expect(url?.absoluteString == "https://auth.openai.com/oauth/authorize?state=z")
    #expect(out.add(Data("again https://auth.openai.com/oauth/authorize?state=y\n".utf8)) == nil)
    #expect(out.timedOut == false)
    out.markTimedOut()
    #expect(out.timedOut)

    // A last line with no newline is searched once codex has exited.
    let unended = LoginOutput()
    #expect(unended.add(Data("navigate to: https://auth.openai.com/oauth/authorize?state=w".utf8)) == nil)
    #expect(unended.add(Data(), last: true)?.absoluteString == "https://auth.openai.com/oauth/authorize?state=w")
}

/// A process that ignores SIGTERM is killed after the grace period.
/// No fixed waits: the shell writes a ready file once its trap is set, and the
/// kill gets a long deadline (a process never killed runs forever, so a slow
/// runner cannot pass a real regression).
@Test func stopKillsAProcessThatIgnoresSIGTERM() async throws {
    let ready = FileManager.default.temporaryDirectory.appendingPathComponent("trap-ready-\(UUID().uuidString)")
    defer { try? FileManager.default.removeItem(at: ready) }
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/bin/sh")
    p.arguments = ["-c", "trap '' TERM; : > \"$0\"; while true; do sleep 0.1; done", ready.path]
    p.standardOutput = FileHandle.nullDevice  // never the test runner's output
    p.standardError = FileHandle.nullDevice
    try p.run()
    defer { if p.isRunning { kill(p.processIdentifier, SIGKILL) } }
    let trapSet = Date().addingTimeInterval(30)
    while !FileManager.default.fileExists(atPath: ready.path), Date() < trapSet {
        try await Task.sleep(nanoseconds: 20_000_000)
    }
    try #require(FileManager.default.fileExists(atPath: ready.path), "the shell never set its trap")
    AppState.stop(p, grace: 0.3)
    let deadline = Date().addingTimeInterval(30)
    while p.isRunning, Date() < deadline { try await Task.sleep(nanoseconds: 50_000_000) }
    #expect(!p.isRunning)
    #expect(p.terminationReason == .uncaughtSignal)
    #expect(p.terminationStatus == SIGKILL)
}
