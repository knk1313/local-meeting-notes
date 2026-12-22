import Foundation

public struct JobRequest: Equatable, Sendable {
    public enum Kind: Equatable, Sendable {
        case record
        case audio(String)
        case note(String)
    }

    public var kind: Kind
    public var title: String
    public var participants: String
    public var tags: String
    public var transcribeOnly: Bool

    public init(kind: Kind, title: String = "", participants: String = "", tags: String = "",
                transcribeOnly: Bool = false) {
        self.kind = kind
        self.title = title
        self.participants = participants
        self.tags = tags
        self.transcribeOnly = transcribeOnly
    }

    public var arguments: [String] {
        var result = ["-m", "app"]
        switch kind {
        case .record: result.append("record")
        case .audio(let path): result.append(path)
        case .note(let path): result += ["note", path]
        }
        let trimmedTitle = title.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmedTitle.isEmpty { result.append("--title=\(trimmedTitle)") }
        let commas = CharacterSet(charactersIn: "、,，").union(.newlines)
        result += Self.split(participants, by: commas).map { "--participant=\($0)" }
        result += Self.split(tags, by: commas.union(.whitespaces)).map { "--tag=\($0)" }
        if case .note = kind { return result }
        if transcribeOnly { result.append("--transcribe-only") }
        return result
    }

    private static func split(_ text: String, by separators: CharacterSet) -> [String] {
        text.components(separatedBy: separators)
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
    }

    /// 会議名・参加者・タグを引き継いで、保存した文字起こしから会議ノートを作る
    public func noteRequest(transcript: String) -> JobRequest {
        JobRequest(kind: .note(transcript), title: title, participants: participants, tags: tags)
    }

    /// 会議名・参加者・タグを引き継いで、録音からやり直す
    public func audioRequest(audio: String) -> JobRequest {
        JobRequest(kind: .audio(audio), title: title, participants: participants, tags: tags,
                   transcribeOnly: transcribeOnly)
    }
}
