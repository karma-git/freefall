import Foundation
import Testing
@testable import FreefallApp

@Test func historyDetailIgnoresASelectionHiddenBySearch() {
    let date = Date(timeIntervalSince1970: 0)
    let unrelated = TaskRecord(id: "1", title: "Shopping", state: "done", started: date, mode: "dryRun")
    let matching = TaskRecord(id: "2", title: "Draft notes", state: "done", started: date, mode: "dryRun")

    #expect(HistoryView.detailTask(from: [unrelated, matching], matching: "NOTES", selection: unrelated.id)?.id == matching.id)
    #expect(HistoryView.detailTask(from: [unrelated], matching: "notes", selection: unrelated.id) == nil)
    #expect(HistoryView.detailTask(from: [unrelated, matching], matching: "", selection: unrelated.id)?.id == unrelated.id)
}

@Test func historySearchIgnoresLeadingAndTrailingWhitespace() {
    let date = Date(timeIntervalSince1970: 0)
    let unrelated = TaskRecord(id: "1", title: "Shopping", state: "done", started: date, mode: "dryRun")
    let matching = TaskRecord(id: "2", title: "Draft notes", state: "done", started: date, mode: "dryRun")
    let tasks = [unrelated, matching]

    #expect(HistoryView.filter(tasks, matching: "  draft notes\n") == [matching])
    #expect(HistoryView.detailTask(from: tasks, matching: "\t \n", selection: unrelated.id)?.id == unrelated.id)
    #expect(HistoryView.filter(tasks, matching: "draft  notes").isEmpty)
}

@Test func historyDistinguishesQueuedAndStoppedTasks() {
    var task = TaskRecord(id: "1", title: "Draft", state: "queued", started: .distantPast, mode: "dryRun")
    #expect(task.historyStatus.glyph == .todo)
    #expect(task.historyStatus.label == "Queued")

    task.state = "stopped"
    #expect(task.historyStatus.glyph == .failed)
    #expect(task.historyStatus.label == "Stopped")

    task.state = "done"
    #expect(task.historyStatus.glyph == .done)
    #expect(task.historyStatus.label == "Completed")
}

/// Public #2595: Copy log is pasted into issues, so a typed value goes out
/// only as its length, as history.json keeps it, while the step list on
/// screen still shows the words.
@Test func copyLogKeepsTypedTextOnlyAsItsLength() {
    var task = TaskRecord(id: "1", title: "Fill the caption", state: "done", started: .distantPast, mode: "background")
    let lines = [
        "click 1036 497", "type \"Abendlicht am See\"", "type #8 \"Titel 42\"", "press tab",
        "done \"Caption set to Abendlicht am See\"",
    ]
    task.steps = lines.enumerated().map { i, line in
        var s = Step(id: "c_\(i)", line: line, text: Step.words(for: line), status: .done)
        s.act = 1000
        return s
    }

    let log = HistoryView.copyLog(task)

    #expect(!log.contains("Abendlicht") && !log.contains("Titel"))
    #expect(log == [
        "click 1036 497\t1.00 s",
        "type [typed 17 chars]\t1.00 s",
        "type #8 [typed 8 chars]\t1.00 s",
        "press tab\t1.00 s",
        "done \"Caption set to [typed 17 chars]\"\t1.00 s",
    ].joined(separator: "\n"))
    #expect(task.steps[1].text == "Typed \"Abendlicht am See\"")  // the record itself is unchanged
}
