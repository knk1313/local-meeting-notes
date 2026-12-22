import Foundation

public enum JobEvent: Equatable, Sendable {
    case started(kind: String, notesDirectory: String)
    case recordingStarted
    case recordingStopped
    case audioSaved(String)
    case transcribing
    case progress(Int)
    case transcriptSaved(String)
    case summarizing
    case noteSaved(String)
    case noSpeech(String)
    case failed(String)

    public init?(line: Data) {
        guard let object = try? JSONSerialization.jsonObject(with: line),
              let values = object as? [String: Any],
              let name = values["event"] as? String else { return nil }
        let path = values["path"] as? String
        let message = values["message"] as? String
        switch name {
        case "started":
            self = .started(kind: values["kind"] as? String ?? "",
                            notesDirectory: values["notes_dir"] as? String ?? "")
        case "recording_started": self = .recordingStarted
        case "recording_stopped": self = .recordingStopped
        case "transcribing": self = .transcribing
        case "summarizing": self = .summarizing
        case "progress":
            guard let percent = values["percent"] as? Int else { return nil }
            self = .progress(percent)
        case "audio_saved":
            guard let path else { return nil }
            self = .audioSaved(path)
        case "transcript_saved":
            guard let path else { return nil }
            self = .transcriptSaved(path)
        case "note_saved":
            guard let path else { return nil }
            self = .noteSaved(path)
        case "no_speech": self = .noSpeech(message ?? "")
        case "failed": self = .failed(message ?? "")
        default: return nil
        }
    }
}

/// 追記中のイベントファイルを、改行までそろった行ごとに読む。バイトのままためるので、文字の途中で切れてもよい
public struct EventLineReader: Sendable {
    private var buffer = Data()

    public init() {}

    public mutating func append(_ data: Data) -> [JobEvent] {
        buffer.append(data)
        var lines = buffer.split(separator: UInt8(ascii: "\n"), omittingEmptySubsequences: false)
        let rest = lines.removeLast()
        let events = lines.compactMap { JobEvent(line: Data($0)) }
        buffer = Data(rest)
        return events
    }

    /// 書き手が終わったあとに、改行のない最後の行を読む
    public mutating func finish() -> [JobEvent] {
        let event = JobEvent(line: buffer)
        buffer = Data()
        return event.map { [$0] } ?? []
    }
}
