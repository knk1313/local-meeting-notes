// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "LocalMeetingNotes",
    platforms: [.macOS("15.0")],
    dependencies: [
        .package(url: "https://github.com/knk1313/mac-settings-ui", from: "0.2.0")
    ],
    targets: [
        .target(name: "MeetingNotesCore", path: "Core"),
        .executableTarget(
            name: "LocalMeetingNotes",
            dependencies: [
                "MeetingNotesCore",
                .product(name: "MacSettingsUI", package: "mac-settings-ui"),
            ],
            path: "App"
        ),
        .testTarget(name: "MeetingNotesCoreTests", dependencies: ["MeetingNotesCore"], path: "Tests/Core"),
        .testTarget(
            name: "LocalMeetingNotesTests",
            dependencies: ["LocalMeetingNotes", "MeetingNotesCore"],
            path: "Tests/App"
        ),
    ]
)
