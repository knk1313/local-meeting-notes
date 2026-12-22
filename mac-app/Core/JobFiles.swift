import Foundation

/// 1回の処理のログとイベントの置き場所
public struct JobFiles: Equatable, Sendable {
    public let log: URL
    public let events: URL

    public init(log: URL, events: URL) {
        self.log = log
        self.events = events
    }

    public static func create(in directory: URL, at date: Date = Date(), keep: Int = 20) throws -> JobFiles {
        let manager = FileManager.default
        try manager.createDirectory(at: directory, withIntermediateDirectories: true)
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "yyyyMMdd-HHmmss"
        let stamp = formatter.string(from: date)
        var name = stamp
        var number = 2
        while manager.fileExists(atPath: directory.appendingPathComponent(name + ".log").path) {
            name = "\(stamp)-\(number)"
            number += 1
        }
        let files = JobFiles(log: directory.appendingPathComponent(name + ".log"),
                             events: directory.appendingPathComponent(name + ".jsonl"))
        try Data().write(to: files.log)
        try Data().write(to: files.events)
        prune(directory, keep: keep)
        return files
    }

    static func prune(_ directory: URL, keep: Int) {
        let manager = FileManager.default
        let names = (try? manager.contentsOfDirectory(atPath: directory.path)) ?? []
        let logs = names.filter { $0.hasSuffix(".log") }.map { String($0.dropLast(4)) }
        for name in logs.sorted(by: >).dropFirst(keep) {
            try? manager.removeItem(at: directory.appendingPathComponent(name + ".log"))
            try? manager.removeItem(at: directory.appendingPathComponent(name + ".jsonl"))
        }
    }

    /// ログの最後の数行。末尾の 8KB だけを読む
    public static func tail(of url: URL, lines: Int = 5) -> String {
        guard let handle = try? FileHandle(forReadingFrom: url) else { return "" }
        defer { try? handle.close() }
        guard let size = try? handle.seekToEnd() else { return "" }
        try? handle.seek(toOffset: size > 8192 ? size - 8192 : 0)
        let data = (try? handle.readToEnd()) ?? Data()
        return String(decoding: data, as: UTF8.self)
            .components(separatedBy: .newlines)
            .filter { !$0.trimmingCharacters(in: .whitespaces).isEmpty }
            .suffix(lines)
            .joined(separator: "\n")
    }
}
