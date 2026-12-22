import Foundation

public struct JobArtifacts: Equatable, Sendable {
    public var audio: String?
    public var transcript: String?
    public var note: String?

    public init(audio: String? = nil, transcript: String? = nil, note: String? = nil) {
        self.audio = audio
        self.transcript = transcript
        self.note = note
    }
}

public struct JobFailure: Equatable, Sendable {
    public var reason: String
    public var artifacts: JobArtifacts

    public init(reason: String, artifacts: JobArtifacts = JobArtifacts()) {
        self.reason = reason
        self.artifacts = artifacts
    }
}

public enum JobState: Equatable, Sendable {
    case idle
    case preparing
    case recording(since: Date)
    case stopping
    case transcribing(percent: Int?)
    case summarizing
    case done(JobArtifacts)
    case noSpeech(String)
    case failed(JobFailure)

    public var isBusy: Bool {
        switch self {
        case .preparing, .recording, .stopping, .transcribing, .summarizing: return true
        case .idle, .done, .noSpeech, .failed: return false
        }
    }
}

/// 1回の処理の状態を、イベントと終了コードだけから決める
public struct JobTracker: Sendable {
    public static let cancelledReason = "中止しました"

    public let request: JobRequest
    public private(set) var state: JobState = .preparing
    public private(set) var artifacts = JobArtifacts()
    private var failureMessage: String?
    private var noSpeechMessage: String?
    private var hasEvents = false

    public init(request: JobRequest) {
        self.request = request
        switch request.kind {
        case .record: break
        case .audio(let path): artifacts.audio = path
        case .note(let path): artifacts.transcript = path
        }
    }

    public mutating func apply(_ event: JobEvent, at now: Date) {
        hasEvents = true
        switch event {
        case .started: break
        case .recordingStarted:
            if state == .preparing { state = .recording(since: now) }
        case .recordingStopped: state = .stopping
        case .audioSaved(let path): artifacts.audio = path
        case .transcribing: state = .transcribing(percent: nil)
        case .progress(let percent): state = .transcribing(percent: min(max(percent, 0), 100))
        case .transcriptSaved(let path): artifacts.transcript = path
        case .summarizing: state = .summarizing
        case .noteSaved(let path): artifacts.note = path
        case .noSpeech(let message): noSpeechMessage = message
        case .failed(let message): failureMessage = message
        }
    }

    public mutating func requestStop() {
        switch state {
        case .preparing, .recording: state = .stopping
        default: break
        }
    }

    public mutating func finish(exitStatus: Int32, logTail: String) {
        if exitStatus == 0 || artifacts.note != nil && exitStatus == 130 {
            state = .done(artifacts)
        } else if let message = noSpeechMessage, request.kind == .record, artifacts.audio != nil {
            // 無音なら録音は破棄される。録音が残っているのは文字起こしの取りこぼしなので、やり直せるようにする
            state = .failed(JobFailure(reason: message, artifacts: artifacts))
        } else if let message = noSpeechMessage {
            state = .noSpeech(message.isEmpty ? "発話がありませんでした" : message)
        } else if exitStatus == 2 && hasEvents && failureMessage == nil {
            state = .noSpeech("発話がありませんでした")
        } else if exitStatus == 130 {
            let nothingSaved = request.kind == .record && artifacts == JobArtifacts()
            let untouched = request.kind != .record && !hasProgress
            state = nothingSaved || untouched
                ? .idle
                : .failed(JobFailure(reason: Self.cancelledReason, artifacts: artifacts))
        } else {
            var reason = failureMessage ?? ""
            if reason.isEmpty { reason = logTail }
            if reason.isEmpty { reason = "終了コード \(exitStatus) で終わりました" }
            state = .failed(JobFailure(reason: reason, artifacts: artifacts))
        }
    }

    /// 音声・文字起こしから始めた処理で、STT か要約まで進んだか
    private var hasProgress: Bool {
        switch state {
        case .transcribing, .summarizing: return true
        default: return false
        }
    }
}
