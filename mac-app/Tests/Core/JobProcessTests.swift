import XCTest
@testable import MeetingNotesCore

final class JobProcessTests: XCTestCase {
    @MainActor
    func testReadsEventsFromARealChildProcessAndStopsItWithSIGINT() async throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: directory) }
        let files = try JobFiles.create(in: directory)
        let script = """
        trap 'echo "{\\"event\\":\\"audio_saved\\",\\"path\\":\\"/a\\"}" >> "$LMN_EVENTS_PATH"; exit 130' INT
        echo hello
        echo '{"event":"recording_started"}' >> "$LMN_EVENTS_PATH"
        while :; do /bin/sleep 0.1 & wait $!; done
        """
        let started = expectation(description: "started")
        let exited = expectation(description: "exited")
        var events: [JobEvent] = []
        var status: Int32 = -1
        let job = JobProcess(
            executable: URL(fileURLWithPath: "/bin/sh"), arguments: ["-c", script],
            directory: directory, files: files,
            onEvent: { event in
                events.append(event)
                if event == .recordingStarted { started.fulfill() }
            },
            onExit: { code in
                status = code
                exited.fulfill()
            }
        )
        try job.start()
        await fulfillment(of: [started], timeout: 10)
        job.interrupt()
        await fulfillment(of: [exited], timeout: 10)

        XCTAssertEqual(status, 130)
        XCTAssertEqual(events, [.recordingStarted, .audioSaved("/a")])
        XCTAssertEqual(JobFiles.tail(of: files.log), "hello")
    }

    func testKeepsOnlyTheNewestRuns() throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: directory) }
        for second in 0..<4 {
            _ = try JobFiles.create(in: directory, at: Date(timeIntervalSince1970: Double(second)), keep: 2)
        }
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: directory.path).count, 4)
    }
}
