import Foundation

/// 子プロセスを起動し、イベントファイルを読み続ける。出力はログファイルへ直接書かせる
@MainActor
public final class JobProcess {
    private let process = Process()
    private let files: JobFiles
    private let onEvent: @MainActor (JobEvent) -> Void
    private let onExit: @MainActor (Int32) -> Void
    private var reader = EventLineReader()
    private var offset: UInt64 = 0
    private var isFinished = false

    public init(executable: URL, arguments: [String], directory: URL, files: JobFiles,
                environment: [String: String] = ProcessInfo.processInfo.environment,
                onEvent: @escaping @MainActor (JobEvent) -> Void,
                onExit: @escaping @MainActor (Int32) -> Void) {
        self.files = files
        self.onEvent = onEvent
        self.onExit = onExit
        var values = environment
        values["PYTHONUNBUFFERED"] = "1"
        values["PYTHONUTF8"] = "1"
        values["LMN_EVENTS_PATH"] = files.events.path
        process.executableURL = executable
        process.arguments = arguments
        process.currentDirectoryURL = directory
        process.environment = values
    }

    public func start() throws {
        let log = try FileHandle(forWritingTo: files.log)
        defer { try? log.close() }
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = log
        process.standardError = log
        process.terminationHandler = { finished in
            var status = finished.terminationStatus
            // ハンドラーを置く前の SIGINT はシグナルでの終了になる。番号の 2 を「発話なし」と取り違えない
            if finished.terminationReason == .uncaughtSignal {
                status += 128
            }
            let result = status
            Task { @MainActor in self.finish(result) }
        }
        try process.run()
        Task { @MainActor in
            while !self.isFinished {
                self.readEvents()
                try? await Task.sleep(nanoseconds: 300_000_000)
            }
        }
    }

    public func interrupt() {
        if process.isRunning { process.interrupt() }
    }

    private func readEvents() {
        guard let handle = try? FileHandle(forReadingFrom: files.events) else { return }
        defer { try? handle.close() }
        guard (try? handle.seek(toOffset: offset)) != nil,
              let data = try? handle.readToEnd(), !data.isEmpty else { return }
        offset += UInt64(data.count)
        for event in reader.append(data) { onEvent(event) }
    }

    private func finish(_ status: Int32) {
        guard !isFinished else { return }
        readEvents()
        for event in reader.finish() { onEvent(event) }
        isFinished = true
        process.terminationHandler = nil
        onExit(status)
    }
}
