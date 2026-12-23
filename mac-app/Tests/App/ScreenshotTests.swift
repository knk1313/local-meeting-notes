import AppKit
import MeetingNotesCore
import SwiftUI
import XCTest
@testable import LocalMeetingNotes

/// LMN_SCREENSHOT_DIR を渡したときだけ、各状態の画面を PNG にする。
/// ImageRenderer は入力欄やスイッチを描けないので、NSHostingView に描かせる
final class ScreenshotTests: XCTestCase {
    @MainActor
    func testRendersEveryState() throws {
        guard let path = ProcessInfo.processInfo.environment["LMN_SCREENSHOT_DIR"] else {
            throw XCTSkip("LMN_SCREENSHOT_DIR がありません")
        }
        let directory = URL(fileURLWithPath: path)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)

        let now = Date()
        let artifacts = JobArtifacts(audio: "/notes/a.wav", transcript: "/notes/a.transcript.txt")
        let states: [(String, JobState)] = [
            ("idle", .idle),
            ("preparing", .preparing),
            ("recording", .recording(since: now.addingTimeInterval(-754))),
            ("processing", .transcribing(percent: 40)),
            ("done", .done(artifacts)),
            ("done-note", .done(JobArtifacts(note: "/notes/a.md"))),
            ("no-speech", .noSpeech("発話がありませんでした")),
            ("failed", .failed(JobFailure(reason: "クレジット残高が不足しています。", artifacts: artifacts))),
        ]
        for (name, state) in states {
            let snapshot = PanelSnapshot(state: state, meetingName: "定例MTG", now: now,
                                         request: JobRequest(kind: .record, title: "定例MTG"))
            let view = PanelView(snapshot: snapshot, input: .constant(PanelInput()), actions: PanelActions())
            try write(view, to: directory.appendingPathComponent("\(name).png"))
        }
        let settings = SettingsView(root: "/Users/me/local-meeting-notes", problems: [],
                                    launchAtLogin: .constant(false), loginError: nil,
                                    actions: SettingsActions())
        try write(settings, to: directory.appendingPathComponent("settings.png"))
    }

    @MainActor
    private func write<Content: View>(_ view: Content, to url: URL) throws {
        let host = NSHostingView(rootView: view.background(Color(nsColor: .windowBackgroundColor)))
        host.frame = NSRect(origin: .zero, size: host.fittingSize)
        let window = NSWindow(contentRect: host.frame, styleMask: [.borderless],
                              backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.appearance = NSAppearance(named: .aqua)
        window.contentView = host
        host.layoutSubtreeIfNeeded()
        RunLoop.current.run(until: Date().addingTimeInterval(0.2))
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.cacheDisplay(in: host.bounds, to: bitmap)
        try XCTUnwrap(bitmap.representation(using: .png, properties: [:])).write(to: url)
        window.close()
    }
}
