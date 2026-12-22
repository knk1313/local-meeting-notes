import ServiceManagement

/// ログイン時に自動で起動する設定(SMAppService.mainApp)。
enum LoginItem {
    static var isEnabled: Bool {
        SMAppService.mainApp.status == .enabled
    }

    /// 切り替える。登録したがシステム設定での承認が必要なときは、ログイン項目の設定を開く。
    static func setEnabled(_ enabled: Bool) throws {
        let service = SMAppService.mainApp
        if enabled {
            try service.register()
            if service.status == .requiresApproval {
                SMAppService.openSystemSettingsLoginItems()
            }
        } else {
            try service.unregister()
        }
    }
}
