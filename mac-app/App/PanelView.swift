import MacSettingsUI
import MeetingNotesCore
import SwiftUI

struct PanelInput: Equatable {
    var title = ""
    var participants = ""
    var tags = ""
    var transcribeOnly = false
}

struct PanelSnapshot {
    var state: JobState
    var meetingName = ""
    var now = Date()
    var problems: [String] = []
    var request: JobRequest?
}

struct PanelActions {
    var start: @MainActor () -> Void = {}
    var stop: @MainActor () -> Void = {}
    var cancel: @MainActor () -> Void = {}
    var pickAudio: @MainActor () -> Void = {}
    var pickTranscript: @MainActor () -> Void = {}
    var openNote: @MainActor (String) -> Void = { _ in }
    var reveal: @MainActor (String) -> Void = { _ in }
    var run: @MainActor (JobRequest) -> Void = { _ in }
    var openLog: @MainActor () -> Void = {}
    var reset: @MainActor () -> Void = {}
    var openSettings: @MainActor () -> Void = {}
    var quit: @MainActor () -> Void = {}
}

func elapsedText(from start: Date, to now: Date) -> String {
    let seconds = max(0, Int(now.timeIntervalSince(start)))
    let time = String(format: "%02d:%02d", seconds / 60 % 60, seconds % 60)
    return seconds >= 3600 ? "\(seconds / 3600):\(time)" : time
}

@MainActor
struct PanelView: View {
    let snapshot: PanelSnapshot
    @Binding var input: PanelInput
    let actions: PanelActions

    @State private var isConfirmingCancel = false

    init(snapshot: PanelSnapshot, input: Binding<PanelInput>, actions: PanelActions) {
        self.snapshot = snapshot
        self._input = input
        self.actions = actions
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            content
            SettingsSection {
                SettingsRow(title: "Local Meeting Notes") {
                    Button("設定…") { actions.openSettings() }.buttonStyle(.settings)
                    Button("終了") { actions.quit() }.buttonStyle(.settings)
                }
            }
        }
        .padding(12)
        .frame(width: 340)
        .onChange(of: snapshot.state.isBusy) { isConfirmingCancel = false }
    }

    @ViewBuilder private var content: some View {
        switch snapshot.state {
        case .idle: idle
        case .preparing: preparing
        case .recording(let since): recording(since)
        case .stopping: processing("録音を停止しています", percent: nil, canCancel: false)
        case .transcribing(let percent): processing("文字起こし中", percent: percent, canCancel: true)
        case .summarizing: processing("要約中", percent: nil, canCancel: true)
        case .done(let artifacts): done(artifacts)
        case .noSpeech(let message): noSpeech(message)
        case .failed(let failure): failed(failure)
        }
    }

    private var idle: some View {
        VStack(alignment: .leading, spacing: 14) {
            if !snapshot.problems.isEmpty {
                SettingsSection("準備が必要です") {
                    ForEach(snapshot.problems, id: \.self) { problem in
                        message(problem)
                    }
                }
            }
            Button {
                actions.start()
            } label: {
                Label("録音を開始", systemImage: "record.circle")
                    .frame(maxWidth: .infinity)
            }
            .buttonStyle(.borderedProminent)
            .controlSize(.large)
            .disabled(!snapshot.problems.isEmpty)

            SettingsSection {
                field("会議名（任意）", text: $input.title)
                SettingsDivider()
                field("参加者（「、」区切り、任意）", text: $input.participants)
                SettingsDivider()
                field("タグ（任意）", text: $input.tags)
                SettingsDivider()
                SettingsToggleRow("文字起こしのみ", isOn: $input.transcribeOnly)
            }
            SettingsSection {
                SettingsRow(title: "音声ファイル") {
                    Button("音声ファイルから作る…") { actions.pickAudio() }.buttonStyle(.settings)
                }
                SettingsDivider()
                SettingsRow(title: "文字起こし") {
                    Button("文字起こしから作り直す…") { actions.pickTranscript() }.buttonStyle(.settings)
                }
            }
            .disabled(!snapshot.problems.isEmpty)
        }
    }

    private var preparing: some View {
        SettingsSection(footer: "許可を求められたら、マイクと画面収録を許可してください。") {
            SettingsRow(title: "準備中", subtitle: snapshot.meetingName) {
                ProgressView().controlSize(.small)
                Button("中止") { actions.stop() }.buttonStyle(.settings)
            }
        }
    }

    private func recording(_ since: Date) -> some View {
        SettingsSection {
            SettingsRow(icon: "record.circle.fill", title: "録音中", subtitle: snapshot.meetingName) {
                Text(elapsedText(from: since, to: snapshot.now)).monospacedDigit()
            }
            SettingsDivider()
            SettingsRow(title: "会議が終わったら") {
                Button("録音を停止") { actions.stop() }.buttonStyle(.settingsDestructive)
            }
        }
    }

    private func processing(_ stage: String, percent: Int?, canCancel: Bool) -> some View {
        SettingsSection(footer: "この画面は閉じても続きます") {
            SettingsRow(title: stage, subtitle: snapshot.meetingName) {
                if let percent {
                    Text("\(percent)%").monospacedDigit().foregroundStyle(.secondary)
                }
                ProgressView().controlSize(.small)
            }
            if let percent {
                ProgressView(value: Double(percent), total: 100)
                    .padding(.horizontal, 14).padding(.bottom, 8)
            }
            if canCancel {
                SettingsDivider()
                if isConfirmingCancel {
                    SettingsRow(title: "中止しますか？") {
                        Button("続ける") { isConfirmingCancel = false }.buttonStyle(.settings)
                        Button("中止する") {
                            isConfirmingCancel = false
                            actions.cancel()
                        }
                        .buttonStyle(.settingsDestructive)
                    }
                } else {
                    SettingsRow(title: "処理を止める") {
                        Button("中止") { isConfirmingCancel = true }.buttonStyle(.settings)
                    }
                }
            }
        }
    }

    private func done(_ artifacts: JobArtifacts) -> some View {
        SettingsSection("完了") {
            SettingsRow(icon: "checkmark.circle", title: snapshot.meetingName, truncation: .middle)
            SettingsDivider()
            if let path = artifacts.note ?? artifacts.transcript {
                SettingsRow(title: artifacts.note == nil ? "文字起こし" : "会議ノート") {
                    Button(artifacts.note == nil ? "開く" : "ノートを開く") { actions.openNote(path) }
                        .buttonStyle(.settings)
                    Button("Finderで表示") { actions.reveal(path) }.buttonStyle(.settings)
                }
                SettingsDivider()
            }
            if artifacts.note == nil, let transcript = artifacts.transcript, let request = snapshot.request {
                SettingsRow(title: "要約はまだです") {
                    Button("会議ノートを作る") { actions.run(request.noteRequest(transcript: transcript)) }
                        .buttonStyle(.settings)
                }
                SettingsDivider()
            }
            SettingsRow(title: "次の録音") {
                Button("次の会議へ") { actions.reset() }.buttonStyle(.settings)
            }
        }
    }

    private func noSpeech(_ text: String) -> some View {
        SettingsSection("発話なし") {
            message(text)
            SettingsDivider()
            SettingsRow(title: "次の録音") {
                Button("閉じる") { actions.reset() }.buttonStyle(.settings)
            }
        }
    }

    private func failed(_ failure: JobFailure) -> some View {
        SettingsSection("失敗") {
            message(failure.reason)
            if let audio = failure.artifacts.audio, let request = snapshot.request {
                SettingsDivider()
                SettingsRow(title: "録音") {
                    Button("録音からやり直す") { actions.run(request.audioRequest(audio: audio)) }
                        .buttonStyle(.settings)
                }
            }
            if let transcript = failure.artifacts.transcript, let request = snapshot.request {
                SettingsDivider()
                SettingsRow(title: "文字起こし") {
                    Button("文字起こしから作る") { actions.run(request.noteRequest(transcript: transcript)) }
                        .buttonStyle(.settings)
                }
            }
            SettingsDivider()
            SettingsRow(title: "詳しい内容") {
                Button("ログを開く") { actions.openLog() }.buttonStyle(.settings)
                Button("閉じる") { actions.reset() }.buttonStyle(.settings)
            }
        }
    }

    private func message(_ text: String) -> some View {
        Text(text)
            .lineLimit(8)
            .fixedSize(horizontal: false, vertical: true)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 14).padding(.vertical, 8)
    }

    private func field(_ placeholder: String, text: Binding<String>) -> some View {
        TextField(placeholder, text: text)
            .textFieldStyle(.plain)
            .padding(.horizontal, 14).padding(.vertical, 8)
    }
}
