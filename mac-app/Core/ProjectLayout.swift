import Foundation

public struct ProjectLayout: Equatable, Sendable {
    public let root: String

    public init(root: String) {
        self.root = root
    }

    public var backend: String { root + "/backend" }
    public var python: String { backend + "/.venv/bin/python" }
    public var dotenv: String { root + "/.env" }
    public var defaultNotes: String { root + "/notes" }

    public func problems(exists: (String) -> Bool = { FileManager.default.fileExists(atPath: $0) }) -> [String] {
        if root.isEmpty || !exists(backend + "/app") {
            return ["リポジトリが見つかりません。設定でリポジトリの場所を選んでください。"]
        }
        var result: [String] = []
        if !exists(python) {
            result.append("Python の仮想環境がありません。README の「準備」のとおりに backend/.venv を作ってください。")
        }
        if !exists(dotenv) {
            result.append(".env がありません。.env.example をコピーして、API キーを入れてください。")
        }
        return result
    }
}
