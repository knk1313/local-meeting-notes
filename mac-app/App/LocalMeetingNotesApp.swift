import AppKit
import MeetingNotesCore
import SwiftUI

@main
struct LocalMeetingNotesApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate
    @StateObject private var model = AppModel.shared

    var body: some Scene {
        MenuBarExtra {
            PanelHost(model: model)
        } label: {
            MenuBarLabel(state: model.state, now: model.now)
        }
        .menuBarExtraStyle(.window)

        Settings {
            SettingsHost(model: model)
        }
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        AppModel.shared.confirmQuit()
    }
}

@MainActor
struct MenuBarLabel: View {
    let state: JobState
    let now: Date

    var body: some View {
        switch state {
        case .recording(let since):
            HStack {
                Image(systemName: "record.circle.fill")
                Text(elapsedText(from: since, to: now))
            }
        case .transcribing(let percent?):
            Text("\(percent)%")
        case .preparing, .stopping, .transcribing, .summarizing:
            Image(systemName: "hourglass")
        case .failed:
            Image(systemName: "exclamationmark.triangle")
        case .idle, .done, .noSpeech:
            Image(systemName: "waveform")
        }
    }
}

@MainActor
struct PanelHost: View {
    @ObservedObject var model: AppModel
    @Environment(\.openSettings) private var openSettings

    var body: some View {
        PanelView(snapshot: model.snapshot, input: $model.input, actions: actions)
            .onAppear { model.refresh() }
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
        actions.openSettings = {
            openSettings()
            NSApp.activate(ignoringOtherApps: true)
        }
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
