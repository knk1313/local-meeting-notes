import XCTest
@testable import MeetingNotesCore

final class JobRequestTests: XCTestCase {
    func testOmitsEveryOptionForEmptyOrBlankInput() {
        XCTAssertEqual(JobRequest(kind: .record, title: "  ", participants: " 、", tags: " ").arguments,
                       ["-m", "app", "record"])
    }

    func testKeepsATitleStartingWithHyphenInOneArgument() {
        XCTAssertEqual(JobRequest(kind: .record, title: "-h").arguments.last, "--title=-h")
    }

    func testSplitsParticipantsOnCommasAndTagsAlsoOnSpaces() {
        let request = JobRequest(kind: .audio("/a b.m4a"), participants: "田中 太郎、佐藤,鈴木，林",
                                 tags: "a b　c", transcribeOnly: true)
        XCTAssertEqual(request.arguments, [
            "-m", "app", "/a b.m4a",
            "--participant=田中 太郎", "--participant=佐藤", "--participant=鈴木", "--participant=林",
            "--tag=a", "--tag=b", "--tag=c", "--transcribe-only",
        ])
    }

    func testNeverPassesTranscribeOnlyToNote() {
        XCTAssertEqual(JobRequest(kind: .note("/t.txt"), transcribeOnly: true).arguments,
                       ["-m", "app", "note", "/t.txt"])
    }
}

final class EventLineReaderTests: XCTestCase {
    func testWaitsForTheRestOfALineCutInsideAJapaneseCharacter() {
        let line = Data(#"{"event":"failed","message":"残高不足"}"#.utf8) + Data("\n".utf8)
        let cut = line.count - 5
        var reader = EventLineReader()
        XCTAssertEqual(reader.append(line.prefix(cut)), [])
        XCTAssertEqual(reader.append(line.suffix(from: cut)), [.failed("残高不足")])
    }

    func testSkipsUnknownBrokenAndEmptyLines() {
        var reader = EventLineReader()
        let text = "\n{\"event\":\"new_one\"}\nnot json\n{\"event\":\"progress\",\"percent\":10}\n"
        XCTAssertEqual(reader.append(Data(text.utf8)), [.progress(10)])
        XCTAssertEqual(reader.append(Data()), [])
    }

    func testReadsALastLineWithoutNewlineWhenFinished() {
        var reader = EventLineReader()
        XCTAssertEqual(reader.append(Data(#"{"event":"summarizing"}"#.utf8)), [])
        XCTAssertEqual(reader.finish(), [.summarizing])
        XCTAssertEqual(reader.finish(), [])
    }
}

final class JobTrackerTests: XCTestCase {
    private let now = Date(timeIntervalSince1970: 0)

    private func finished(_ events: [JobEvent], status: Int32, tail: String = "",
                          request: JobRequest = JobRequest(kind: .record)) -> JobState {
        var tracker = JobTracker(request: request)
        events.forEach { tracker.apply($0, at: now) }
        tracker.finish(exitStatus: status, logTail: tail)
        return tracker.state
    }

    func testRecordsOnlyAfterTheHelperSaysSo() {
        var tracker = JobTracker(request: JobRequest(kind: .record))
        XCTAssertEqual(tracker.state, .preparing)
        tracker.apply(.recordingStarted, at: now)
        XCTAssertEqual(tracker.state, .recording(since: now))
    }

    func testStaysStoppingWhenRecordingStartsAfterAStopRequest() {
        var tracker = JobTracker(request: JobRequest(kind: .record))
        tracker.requestStop()
        tracker.apply(.recordingStarted, at: now)
        XCTAssertEqual(tracker.state, .stopping)
    }

    func testIsDoneWithTheSavedPaths() {
        XCTAssertEqual(finished([.audioSaved("/a"), .noteSaved("/n")], status: 0),
                       .done(JobArtifacts(audio: "/a", note: "/n")))
    }

    func testReturnsToIdleOn130WhenNothingWasSaved() {
        XCTAssertEqual(finished([], status: 130), .idle)
    }

    func testReportsCancellationWithSavedFilesOn130() {
        XCTAssertEqual(finished([.audioSaved("/a")], status: 130),
                       .failed(JobFailure(reason: "中止しました", artifacts: JobArtifacts(audio: "/a"))))
    }

    func testShowsTheLogTailWhenItFailsWithoutEventsEvenWithStatus2() {
        XCTAssertEqual(finished([], status: 2, tail: "usage"), .failed(JobFailure(reason: "usage")))
    }

    func testReportsNoSpeech() {
        XCTAssertEqual(finished([.noSpeech("無音")], status: 2), .noSpeech("無音"))
    }

    func testOffersARetryWhenTheTranscriptIsEmptyButTheRecordingRemains() {
        XCTAssertEqual(finished([.audioSaved("/a"), .transcribing, .noSpeech("空でした")], status: 2),
                       .failed(JobFailure(reason: "空でした", artifacts: JobArtifacts(audio: "/a"))))
    }

    func testKeepsTheSourceFileForRetry() {
        XCTAssertEqual(finished([.failed("x")], status: 1, request: JobRequest(kind: .note("/t"))),
                       .failed(JobFailure(reason: "x", artifacts: JobArtifacts(transcript: "/t"))))
    }
}

final class ProjectLayoutTests: XCTestCase {
    func testAsksForTheRepositoryWhenTheRootIsEmpty() {
        XCTAssertEqual(ProjectLayout(root: "").problems(exists: { _ in true }).count, 1)
    }

    func testListsBothTheMissingPythonAndDotenv() {
        let layout = ProjectLayout(root: "/r")
        XCTAssertEqual(layout.problems(exists: { $0 == "/r/backend/app" }).count, 2)
        XCTAssertEqual(layout.problems(exists: { _ in true }), [])
    }
}
