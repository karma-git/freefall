import Foundation
import Testing
@testable import FreefallCore

/// #591: `FileHandle.availableData` raised an uncaught Objective-C exception
/// on EAGAIN and crashed the app; `PipeRead` reports it as "nothing yet".
@Suite struct PipeReadTests {
    static func nonBlocking(_ h: FileHandle) {
        let fd = h.fileDescriptor
        _ = fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK)
    }

    @Test func dataThenEnd() throws {
        let p = Pipe()
        p.fileHandleForWriting.write(Data("hello".utf8))
        try p.fileHandleForWriting.close()
        #expect(PipeRead.next(p.fileHandleForReading) == .data(Data("hello".utf8)))
        #expect(PipeRead.next(p.fileHandleForReading) == .end)
        #expect(PipeRead.available(p.fileHandleForReading).isEmpty)  // the end reads as empty, as before
    }

    @Test func eagainIsNotYetNotACrash() throws {
        // The exact failure: a non-blocking pipe with nothing in it. availableData raises
        // NSFileHandleOperationException here: "Resource temporarily unavailable".
        let p = Pipe()
        Self.nonBlocking(p.fileHandleForReading)
        #expect(PipeRead.next(p.fileHandleForReading) == .notYet)
        #expect(PipeRead.available(p.fileHandleForReading).isEmpty)
        p.fileHandleForWriting.write(Data("a".utf8))
        #expect(PipeRead.next(p.fileHandleForReading) == .data(Data("a".utf8)))
        try p.fileHandleForWriting.close()
        // EOF can still read as "not yet" just after the close (a process another
        // test spawns at that moment may hold the write end for a while): poll for
        // the end, 5 s at most. Data here is a failure: the loop stops on it.
        var last = PipeRead.next(p.fileHandleForReading)
        let deadline = Date().addingTimeInterval(5)
        while last == .notYet, Date() < deadline {
            Thread.sleep(forTimeInterval: 0.01)
            last = PipeRead.next(p.fileHandleForReading)
        }
        #expect(last == .end)
    }

    @Test func oneReadDoesNotWaitForMoreWhileTheWriterRuns() {
        // A child that prints its sign-in link and keeps running must be heard now,
        // not when it exits (FileHandle.read(upToCount:) would wait for the end).
        let p = Pipe()
        p.fileHandleForWriting.write(Data("link\n".utf8))
        #expect(PipeRead.next(p.fileHandleForReading) == .data(Data("link\n".utf8)))
    }

    @Test func readsAreCappedAtMax() throws {
        let p = Pipe()
        p.fileHandleForWriting.write(Data("abcdef".utf8))
        try p.fileHandleForWriting.close()
        #expect(PipeRead.next(p.fileHandleForReading, max: 4) == .data(Data("abcd".utf8)))
        #expect(PipeRead.next(p.fileHandleForReading, max: 4) == .data(Data("ef".utf8)))
        #expect(PipeRead.next(p.fileHandleForReading, max: 4) == .end)
    }

    @Test func badDescriptorEnds() {
        #expect(PipeRead.next(fd: -1) == .end)
    }

    @Test func waitLoopReadsEverythingOnANonBlockingPipe() throws {
        // SpeechModel's loop: it must wait through EAGAIN, not stop or crash, and end at EOF.
        let p = Pipe()
        Self.nonBlocking(p.fileHandleForReading)
        let w = p.fileHandleForWriting
        // The writer gets a thread of its own: on a GCD global queue it waited
        // for a pool thread, which took 60 s on a busy 3-CPU runner.
        Thread {
            for i in 0..<5 {
                Thread.sleep(forTimeInterval: 0.02)
                w.write(Data("line \(i)\n".utf8))
            }
            try? w.close()
        }.start()
        var all = Data()
        while let d = PipeRead.wait(p.fileHandleForReading) { all.append(d) }
        #expect(String(decoding: all, as: UTF8.self) == (0..<5).map { "line \($0)\n" }.joined())
    }

    @Test func handlerSurvivesAnotherReaderMakingThePipeNonBlocking() throws {
        // codexLogin's race: the exit handler sets O_NONBLOCK and drains the pipe
        // while a readabilityHandler call is still running, which then reads
        // nothing (EAGAIN). That handler must see empty data, never raise, and no
        // byte is lost. The timing is not forced, so a run may miss the race;
        // eagainIsNotYetNotACrash covers the failing read itself every time.
        for _ in 0..<20 {
            let p = Pipe()
            let r = p.fileHandleForReading, w = p.fileHandleForWriting
            let lock = NSLock()
            var got = Data()
            r.readabilityHandler = { h in
                let d = PipeRead.available(h)
                lock.lock(); got.append(d); lock.unlock()
            }
            let payload = Data(repeating: 0x61, count: 512)
            for _ in 0..<20 { w.write(payload) }
            Self.nonBlocking(r)
            var stolen = Data()
            var buffer = [UInt8](repeating: 0, count: 4096)
            for _ in 0..<50 {
                let n = read(r.fileDescriptor, &buffer, buffer.count)
                if n > 0 { stolen.append(buffer, count: n) }
            }
            try w.close()
            Thread.sleep(forTimeInterval: 0.05)
            r.readabilityHandler = nil
            while case .data(let d) = PipeRead.next(r) { stolen.append(d) }
            Thread.sleep(forTimeInterval: 0.05)  // a handler call already running finishes
            lock.lock()
            #expect(got.count + stolen.count == payload.count * 20)
            lock.unlock()
            try r.close()
        }
    }
}
