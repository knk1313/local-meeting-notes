import MacSettingsUI
import SwiftUI

struct SettingsActions {
    var chooseRoot: @MainActor () -> Void = {}
    var openMicrophone: @MainActor () -> Void = {}
    var openScreenCapture: @MainActor () -> Void = {}
}

/// 設定画面。
@MainActor
struct SettingsView: View {
    let root: String
    let problems: [String]
    @Binding var launchAtLogin: Bool
    let loginError: String?
    let actions: SettingsActions

    var body: some View {
        SettingsPage {
            SettingsSection("リポジトリ") {
                SettingsRow(title: "場所", subtitle: root.isEmpty ? "未設定" : root) {
                    Button("変更…") { actions.chooseRoot() }.buttonStyle(.settings)
                }
            }
            SettingsSection("準備の状態") {
                if problems.isEmpty {
                    SettingsRow(icon: "checkmark.circle", title: "Python と .env がそろっています")
                } else {
                    ForEach(problems, id: \.self) { problem in
                        Text(problem)
                            .fixedSize(horizontal: false, vertical: true)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.horizontal, 14).padding(.vertical, 8)
                    }
                }
            }
            SettingsSection("一般", footer: loginError) {
                SettingsToggleRow("ログイン時に起動", isOn: $launchAtLogin)
            }
            SettingsSection("許可", footer: "録音には、マイクと画面収録の許可が必要です。") {
                SettingsRow(title: "マイク") {
                    Button("設定を開く…") { actions.openMicrophone() }.buttonStyle(.settings)
                }
                SettingsDivider()
                SettingsRow(title: "画面収録") {
                    Button("設定を開く…") { actions.openScreenCapture() }.buttonStyle(.settings)
                }
            }
        }
        .frame(width: 480, height: 520)
    }
}
