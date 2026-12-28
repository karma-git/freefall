import Foundation
import FreefallCore
import Testing
@testable import FreefallApp

/// Remove tells its caller whether the model is gone, so Settings keeps a
/// model selected when its removal failed (public #594).
@MainActor
@Test(arguments: [true, false])
func speechModelRemovalReportsWhetherTheModelWasRemoved(succeeds: Bool) async throws {
    let dir = FileManager.default.temporaryDirectory.appendingPathComponent("ffspeech-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: dir) }
    let tool = dir.appendingPathComponent("tool").path
    let script = """
    #!/bin/sh
    case "$2" in
      status) echo "whisper:small ready";;
      remove) exit \(succeeds ? 0 : 1);;
    esac
    """
    try (script + "\n").write(toFile: tool, atomically: true, encoding: .utf8)
    try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: tool)
    var ready = SpeechInstall()
    ready.status(line: "whisper:small ready")
    let models = SpeechModels(preview: ready)
    models.tool = { (tool, $0) }
    let id = "whisper:small"
    #expect(models.state(id) == .ready)
    let removed = await withCheckedContinuation { continuation in
        models.remove(id) { continuation.resume(returning: $0) }
    }
    #expect(removed == succeeds)
    if succeeds {
        #expect(models.state(id) == .missing)
    } else {
        #expect(models.removalErrors[id] != nil)
        #expect(models.state(id) == .ready)
    }
}

@MainActor
@Test func aFailedModelCheckShowsAnErrorAndKeepsTheLastStates() async {
    var ready = SpeechInstall()
    ready.status(line: "whisper:small ready")
    let models = SpeechModels(preview: ready)
    models.tool = { ("/usr/bin/false", $0) }
    models.refresh()
    for _ in 0..<200 where models.statusError == nil { try? await Task.sleep(for: .milliseconds(10)) }
    #expect(models.statusError != nil)
    #expect(models.available)
    #expect(models.state("whisper:small") == .ready)
}
