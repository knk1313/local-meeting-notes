import AppKit
import Combine
import MacSettingsUI
import MeetingNotesCore
import SwiftUI

@main
struct LocalMeetingNotesApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate

    /// 画面は AppDelegate が出す。ここは、入力欄のコピーや貼り付けに要る標準のメニューのために残す
    var body: some Scene {
        Settings { EmptyView() }
            .commands {
                CommandGroup(replacing: .appSettings) {
                    Button("設定…") { delegate.openSettings() }
                        .keyboardShortcut(",")
                }
            }
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    private let model = AppModel.shared
    private var statusItem: NSStatusItem?
    private var panel: MenuPanelController?
    private lazy var settingsWindow = SettingsWindow(
        title: "Local Meeting Notes の設定", size: NSSize(width: 480, height: 520), styleMask: [.titled, .closable]
    ) { [model] in SettingsHost(model: model) }
    private var labelUpdates: AnyCancellable?

    func applicationDidFinishLaunching(_ notification: Notification) {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        // ⌘ドラッグで動かした位置を、次の起動に引き継ぐ
        item.autosaveName = "LocalMeetingNotes.status"
        item.button?.target = self
        item.button?.action = #selector(togglePanel(_:))
        statusItem = item

        panel = MenuPanelController(content: PanelHost(model: model) { [weak self] in self?.openSettings() })
        labelUpdates = model.$state.combineLatest(model.$now).sink { [weak self] state, now in
            guard let button = self?.statusItem?.button else { return }
            MenuBarLabel(state: state, now: now).apply(to: button)
        }
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        model.confirmQuit()
    }

    @objc private func togglePanel(_ sender: NSStatusBarButton) {
        model.refresh()
        panel?.toggle(from: sender)
    }

    func openSettings() {
        panel?.close()
        model.refresh()
        settingsWindow.show()
    }
}

/// メニューバーに出すアイコンと文字
struct MenuBarLabel: Equatable {
    var symbol: String?
    var text = ""

    init(state: JobState, now: Date) {
        switch state {
        case .recording(let since):
            symbol = "record.circle.fill"
            text = elapsedText(from: since, to: now)
        case .transcribing(let percent?):
            text = "\(percent)%"
        case .preparing, .stopping, .transcribing, .summarizing:
            symbol = "hourglass"
        case .failed:
            symbol = "exclamationmark.triangle"
        case .idle, .done, .noSpeech:
            symbol = "text.bubble"
        }
    }

    @MainActor
    func apply(to button: NSStatusBarButton) {
        let image = symbol.flatMap { NSImage(systemSymbolName: $0, accessibilityDescription: nil) }
        image?.isTemplate = true
        button.image = image
        button.imagePosition = text.isEmpty ? .imageOnly : (image == nil ? .noImage : .imageLeading)
        button.font = .monospacedDigitSystemFont(ofSize: NSFont.systemFontSize, weight: .regular)
        button.title = text
        button.toolTip = "Local Meeting Notes"
        button.setAccessibilityLabel(text.isEmpty ? "Local Meeting Notes" : "Local Meeting Notes \(text)")
    }
}

@MainActor
struct PanelHost: View {
    @ObservedObject var model: AppModel
    let openSettings: @MainActor () -> Void

    var body: some View {
        PanelView(snapshot: model.snapshot, input: $model.input, actions: actions)
    }

    private var actions: PanelActions {
        var actions = PanelActions()
        actions.start = { model.startRecording() }
        actions.stop = { model.stop() }
        actions.cancel = { model.cancel() }
        actions.pickAudio = { model.pickAudio() }
        actions.pickTranscript = { model.pickTranscript() }
        actions.openNote = { model.open($0) }
        actions.reveal = { model.reveal($0) }
        actions.run = { model.run($0) }
        actions.openLog = { model.openLog() }
        actions.reset = { model.reset() }
        actions.openSettings = openSettings
        actions.quit = { NSApp.terminate(nil) }
        return actions
    }
}

@MainActor
struct SettingsHost: View {
    @ObservedObject var model: AppModel

    var body: some View {
        SettingsView(
            root: model.root,
            problems: model.problems,
            launchAtLogin: Binding(get: { model.launchAtLogin }, set: { model.setLaunchAtLogin($0) }),
            loginError: model.loginError,
            actions: actions
        )
        .onAppear { model.refresh() }
    }

    private var actions: SettingsActions {
        var actions = SettingsActions()
        actions.chooseRoot = { model.chooseRoot() }
        actions.openMicrophone = { model.openPrivacySettings("Privacy_Microphone") }
        actions.openScreenCapture = { model.openPrivacySettings("Privacy_ScreenCapture") }
        return actions
    }
}
