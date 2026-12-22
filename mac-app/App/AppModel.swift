import AppKit
import MeetingNotesCore
import SwiftUI
import UniformTypeIdentifiers

@MainActor
final class AppModel: ObservableObject {
    static let shared = AppModel()

    @Published private(set) var state: JobState = .idle
    @Published private(set) var now = Date()
    @Published var input = PanelInput()
    @Published private(set) var root: String
    @Published private(set) var problems: [String] = []
    @Published private(set) var launchAtLogin = LoginItem.isEnabled
    @Published private(set) var loginError: String?

    private var tracker: JobTracker?
    private var job: JobProcess?
    private var logURL: URL?
    private var clock: Task<Void, Never>?
    private let notifier = Notifier()

    private static let rootKey = "LMNProjectRoot"
    private static let notesKey = "LMNNotesDirectory"

    private init() {
        root = UserDefaults.standard.string(forKey: Self.rootKey)
            ?? Bundle.main.object(forInfoDictionaryKey: Self.rootKey) as? String
            ?? ""
        refresh()
    }

    var layout: ProjectLayout { ProjectLayout(root: root) }

    var snapshot: PanelSnapshot {
        PanelSnapshot(state: state, meetingName: meetingName, now: now,
                      problems: problems, request: tracker?.request)
    }

    var meetingName: String {
        if let note = tracker?.artifacts.note {
            return URL(fileURLWithPath: note).deletingPathExtension().lastPathComponent
        }
        let title = tracker?.request.title.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return title.isEmpty ? "会議名なし" : title
    }

    func refresh() {
        problems = layout.problems()
        launchAtLogin = LoginItem.isEnabled
    }

    // MARK: - 処理

    func startRecording() {
        run(request(kind: .record))
    }

    func run(_ request: JobRequest) {
        refresh()
        guard !state.isBusy else { return }
        var newTracker = JobTracker(request: request)
        do {
            let logs = FileManager.default.homeDirectoryForCurrentUser
                .appendingPathComponent("Library/Logs/Local Meeting Notes")
            let files = try JobFiles.create(in: logs)
            logURL = files.log
            let process = JobProcess(
                executable: URL(fileURLWithPath: layout.python),
                arguments: request.arguments,
                directory: URL(fileURLWithPath: layout.backend),
                files: files,
                onEvent: { [weak self] event in self?.receive(event) },
                onExit: { [weak self] status in self?.finish(status) }
            )
            try process.start()
            job = process
            tracker = newTracker
            state = newTracker.state
            input = PanelInput()
            startClock()
            notifier.requestPermission()
        } catch {
            newTracker.finish(exitStatus: 1, logTail: "起動できませんでした: \(error.localizedDescription)")
            tracker = newTracker
            state = newTracker.state
        }
    }

    /// 録音を止める。準備中なら中止になる
    func stop() {
        guard var current = tracker else { return }
        switch current.state {
        case .preparing, .recording:
            job?.interrupt()
            current.requestStop()
            tracker = current
            state = current.state
        default:
            break
        }
    }

    /// 文字起こしと要約を途中で止める
    func cancel() {
        switch state {
        case .transcribing, .summarizing: job?.interrupt()
        default: break
        }
    }

    func reset() {
        guard !state.isBusy else { return }
        tracker = nil
        state = .idle
        refresh()
    }

    private func receive(_ event: JobEvent) {
        if case .started(_, let notes) = event, !notes.isEmpty {
            UserDefaults.standard.set(notes, forKey: Self.notesKey)
        }
        tracker?.apply(event, at: Date())
        if let tracker { state = tracker.state }
    }

    private func finish(_ status: Int32) {
        let tail = logURL.map { JobFiles.tail(of: $0) } ?? ""
        tracker?.finish(exitStatus: status, logTail: tail)
        job = nil
        clock?.cancel()
        guard let tracker else { return }
        state = tracker.state
        switch tracker.state {
        case .done(let artifacts):
            notifier.post(title: "会議ノートの処理が終わりました", body: meetingName,
                          path: artifacts.note ?? artifacts.transcript)
        case .failed(let failure):
            notifier.post(title: "会議ノートを作れませんでした", body: failure.reason, path: nil)
        case .noSpeech(let message):
            notifier.post(title: "発話がありませんでした", body: message, path: nil)
        default:
            break
        }
    }

    private func startClock() {
        clock?.cancel()
        now = Date()
        clock = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 1_000_000_000)
                self?.now = Date()
            }
        }
    }

    private func request(kind: JobRequest.Kind) -> JobRequest {
        JobRequest(kind: kind, title: input.title, participants: input.participants,
                   tags: input.tags, transcribeOnly: input.transcribeOnly)
    }

    // MARK: - ファイル

    func pickAudio() {
        guard let path = pick(folder: "audio", types: [.audio, .mpeg4Movie]) else { return }
        run(request(kind: .audio(path)))
    }

    func pickTranscript() {
        guard let path = pick(folder: "transcripts", types: [.plainText]) else { return }
        run(request(kind: .note(path)))
    }

    private func pick(folder: String, types: [UTType]) -> String? {
        let notes = UserDefaults.standard.string(forKey: Self.notesKey) ?? layout.defaultNotes
        let panel = NSOpenPanel()
        panel.allowedContentTypes = types
        panel.allowsMultipleSelection = false
        panel.canChooseDirectories = false
        panel.showsHiddenFiles = false
        panel.directoryURL = URL(fileURLWithPath: notes).appendingPathComponent(folder)
        NSApp.activate(ignoringOtherApps: true)
        guard panel.runModal() == .OK else { return nil }
        return panel.url?.path
    }

    func open(_ path: String) {
        NSWorkspace.shared.open(URL(fileURLWithPath: path))
    }

    func reveal(_ path: String) {
        NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: path)])
    }

    func openLog() {
        if let logURL { NSWorkspace.shared.open(logURL) }
    }

    // MARK: - 設定

    func chooseRoot() {
        let panel = NSOpenPanel()
        panel.title = "local-meeting-notes のリポジトリを選ぶ"
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        NSApp.activate(ignoringOtherApps: true)
        guard panel.runModal() == .OK, let path = panel.url?.path else { return }
        root = path
        UserDefaults.standard.set(path, forKey: Self.rootKey)
        UserDefaults.standard.removeObject(forKey: Self.notesKey)
        refresh()
    }

    func setLaunchAtLogin(_ enabled: Bool) {
        do {
            try LoginItem.setEnabled(enabled)
            loginError = nil
        } catch {
            loginError = "切り替えられませんでした: \(error.localizedDescription)"
        }
        launchAtLogin = LoginItem.isEnabled
    }

    func openPrivacySettings(_ anchor: String) {
        let address = "x-apple.systempreferences:com.apple.preference.security?\(anchor)"
        if let url = URL(string: address) { NSWorkspace.shared.open(url) }
    }

    // MARK: - 終了

    func confirmQuit() -> NSApplication.TerminateReply {
        let alert = NSAlert()
        switch state {
        case .preparing, .recording:
            alert.messageText = "録音中です"
            alert.informativeText = "録音を止めて終了すると、文字起こしと保存は裏で続きます。"
            alert.addButton(withTitle: "録音を止めて終了")
            alert.addButton(withTitle: "終了しない")
        case .stopping, .transcribing, .summarizing:
            alert.messageText = "処理は裏で続きます"
            alert.informativeText = "アプリを終了しても、文字起こしと保存は最後まで続きます。"
            alert.addButton(withTitle: "終了")
            alert.addButton(withTitle: "終了しない")
        default:
            return .terminateNow
        }
        NSApp.activate(ignoringOtherApps: true)
        guard alert.runModal() == .alertFirstButtonReturn else { return .terminateCancel }
        stop()
        return .terminateNow
    }
}
