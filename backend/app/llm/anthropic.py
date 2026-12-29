"""Claude APIを使った会議の要約・タスク抽出。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from anthropic import (
    APIConnectionError,
    APIError,
    Anthropic,
    AuthenticationError,
    InternalServerError,
    RateLimitError,
)

from app.llm.base import LlmConnectionError, LlmError, MeetingAnalysis, MeetingAnalyzer, Task
from app.settings import settings


PROMPT_PATH = Path(__file__).resolve().parents[1] / "prompts" / "meeting_analysis.md"

#: 残高不足を表す Anthropic のエラーメッセージ断片。リトライでは回復しない。
CREDIT_BALANCE_MESSAGE = "credit balance"

#: 1回の応答で使える最大トークン数。思考と会議分析結果の両方を含む。
MAX_TOKENS = 16_000

#: 会議分析結果の JSON Schema。構造化出力 (output_config.format) で返させる。
MEETING_ANALYSIS_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {
            "type": ["string", "null"],
            "description": "内容から付けた短い会議名。判断できない場合は null。",
        },
        "participants": {
            "type": "array",
            "items": {"type": "string"},
            "description": "発言から名前が分かる参加者。話者ラベルは含めない。",
        },
        "summary": {
            "type": "array",
            "items": {"type": "string"},
            "description": "会議の要点。",
        },
        "decisions": {
            "type": "array",
            "items": {"type": "string"},
            "description": "会議で決定した事項。",
        },
        "open_questions": {
            "type": "array",
            "items": {"type": "string"},
            "description": "会議で未決の事項や確認が必要な事項。",
        },
        "tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "実行する内容。"},
                    "assignee": {
                        "type": ["string", "null"],
                        "description": "担当者。不明な場合は null。",
                    },
                    "due_date": {
                        "type": ["string", "null"],
                        "description": "期限。不明な場合は null。",
                    },
                },
                "required": ["title", "assignee", "due_date"],
                "additionalProperties": False,
            },
            "description": "会議で合意・依頼された実行タスク。",
        },
    },
    "required": ["title", "participants", "summary", "decisions", "open_questions", "tasks"],
    "additionalProperties": False,
}


class ClaudeMeetingAnalyzer(MeetingAnalyzer):
    """Claude APIを利用して文字起こしを会議情報へ変換する。"""

    def __init__(
        self,
        *,
        model: str,
        client: Anthropic | None = None,
        workspace_id: str | None = None,
        prompt_path: Path = PROMPT_PATH,
    ) -> None:
        """分析器を初期化する。"""
        if not model.strip():
            raise ValueError("Claudeのモデル名を指定してください。")

        self._model = model
        self._client = client if client is not None else _create_client(workspace_id)
        self._prompt_path = prompt_path

    def analyze(self, transcript: str) -> MeetingAnalysis:
        """文字起こし全文をClaudeへ渡し、構造化した会議情報を返す。"""
        if not transcript.strip():
            raise LlmError("文字起こしが空です。")

        prompt = _load_prompt(self._prompt_path, transcript)
        try:
            response = self._client.messages.create(
                model=self._model,
                # 思考に使うトークンも max_tokens に数えられるため、余裕を持たせる。
                max_tokens=MAX_TOKENS,
                messages=[{"role": "user", "content": prompt}],
                # tool_choice でツールを強制する方式は新しいモデルで 400 になるため、
                # 構造化出力でスキーマどおりの JSON を返させる。
                output_config={
                    "format": {"type": "json_schema", "schema": MEETING_ANALYSIS_SCHEMA}
                },
            )
        # 次の3つは SDK も送り直すが、数秒で諦める。スリープから戻った直後や混雑には足りないため、呼び出し元でも待って送り直す。
        except APIConnectionError as exc:
            raise LlmConnectionError(f"Claude との通信が切れました: {_error_message(exc)}") from exc
        except InternalServerError as exc:
            raise LlmConnectionError(
                f"Claude のサーバーがエラーを返しました（{exc.status_code}）: {_error_message(exc)}"
            ) from exc
        except RateLimitError as exc:
            raise LlmConnectionError(f"Claude APIのレート制限に達しました: {_error_message(exc)}") from exc
        except AuthenticationError as exc:
            raise LlmError(
                "Anthropic APIキーが拒否されました。.env の ANTHROPIC_API_KEY を確認してください。"
            ) from exc
        except APIError as exc:
            message = str(exc)
            if "anthropic-workspace-id is required" in message:
                raise LlmError(
                    "このANTHROPIC_API_KEYにはWorkspace IDが必要です。"
                    " .env に ANTHROPIC_WORKSPACE_ID を設定してください。"
                ) from exc
            # 残高不足はリトライしても回復しないため、理由をそのまま伝える。
            if CREDIT_BALANCE_MESSAGE in message.lower():
                raise LlmError(
                    "Anthropicのクレジット残高が不足しています。"
                    "https://console.anthropic.com/settings/billing で確認してください。"
                ) from exc
            # 理由が分からないと対処できないため、APIの説明をそのまま伝える。
            raise LlmError(f"Claudeによる会議分析に失敗しました: {_error_message(exc)}") from exc

        return _to_meeting_analysis(response)


def create_default_analyzer() -> ClaudeMeetingAnalyzer:
    """`.env` の設定を使ったClaude分析器を生成する。"""
    if not settings.anthropic_api_key:
        raise LlmError("ANTHROPIC_API_KEY が設定されていません。")
    if not settings.claude_model:
        raise LlmError("CLAUDE_MODEL が設定されていません。")
    return ClaudeMeetingAnalyzer(
        model=settings.claude_model,
        workspace_id=settings.anthropic_workspace_id,
    )


def _create_client(workspace_id: str | None) -> Anthropic:
    """Workspace IDがある場合だけ、Claude APIの対象Workspaceを指定する。"""
    if not workspace_id:
        return Anthropic()
    return Anthropic(default_headers={"anthropic-workspace-id": workspace_id})


def _error_message(error: APIError) -> str:
    """Anthropicのエラー応答から、利用者に見せる説明を取り出す。

    ``{"error": {"message": ...}}`` の形の本文があればそれを使い、無ければ例外の文字列を使う。
    """
    body = getattr(error, "body", None)
    if isinstance(body, Mapping):
        detail = body.get("error")
        if isinstance(detail, Mapping) and isinstance(detail.get("message"), str):
            return detail["message"]
    return getattr(error, "message", None) or str(error)


def _load_prompt(path: Path, transcript: str) -> str:
    """プロンプトファイルを読み込み、文字起こしを埋め込む。"""
    try:
        template = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise LlmError(f"プロンプトを読み込めません: {path}") from exc

    placeholder = "{{transcript}}"
    if placeholder not in template:
        raise LlmError(f"プロンプトに {placeholder} がありません: {path}")
    return template.replace(placeholder, transcript)


def _to_meeting_analysis(response: Any) -> MeetingAnalysis:
    """Claudeの構造化出力レスポンスを会議分析結果へ変換する。"""
    stop_reason = getattr(response, "stop_reason", None)
    if stop_reason == "refusal":
        raise LlmError("Claudeが会議分析を断りました。文字起こしの内容を確認してください。")
    if stop_reason == "max_tokens":
        raise LlmError(
            "Claudeの応答が長さの上限で途中で切れました。"
            " 会議が長すぎる可能性があります。"
        )

    text = "".join(
        getattr(block, "text", "")
        for block in response.content
        if getattr(block, "type", None) == "text"
    )
    if not text.strip():
        raise LlmError("Claudeのレスポンスに会議分析結果が含まれていません。")

    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LlmError("Claudeの会議分析結果をJSONとして読めません。") from exc
    return _analysis_from_payload(payload)


def _analysis_from_payload(payload: Any) -> MeetingAnalysis:
    """構造化出力のJSONを検証し、会議分析結果を生成する。"""
    if not isinstance(payload, Mapping):
        raise LlmError("Claudeの会議分析結果が不正です。")

    tasks = _tasks_from_payload(payload.get("tasks"))
    return MeetingAnalysis(
        summary=_string_list(payload.get("summary"), "summary"),
        decisions=_string_list(payload.get("decisions"), "decisions"),
        open_questions=_string_list(payload.get("open_questions"), "open_questions"),
        tasks=tasks,
        title=_optional_title(payload.get("title")),
        # 会議名・参加者は補助の情報なので、欠けていても要約は捨てない。
        participants=[
            name.strip() for name in _string_list(payload.get("participants", []), "participants") if name.strip()
        ],
    )


def _optional_title(value: Any) -> str | None:
    """推定した会議名を検証する。空や欠落は「推定できなかった」として扱う。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise LlmError("Claudeの title が不正です。")
    return value.strip() or None


def _string_list(value: Any, field_name: str) -> list[str]:
    """文字列リスト形式の項目を検証する。"""
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise LlmError(f"Claudeの {field_name} が不正です。")
    return value


def _tasks_from_payload(value: Any) -> list[Task]:
    """タスク一覧を検証し、Taskのリストへ変換する。"""
    if not isinstance(value, list):
        raise LlmError("Claudeの tasks が不正です。")

    tasks: list[Task] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise LlmError("Claudeの tasks に不正な項目があります。")

        title = item.get("title")
        assignee = item.get("assignee")
        due_date = item.get("due_date")
        if not isinstance(title, str) or not title.strip():
            raise LlmError("Claudeのタスク名が不正です。")
        if assignee is not None and not isinstance(assignee, str):
            raise LlmError("Claudeのタスク担当者が不正です。")
        if due_date is not None and not isinstance(due_date, str):
            raise LlmError("Claudeのタスク期限が不正です。")

        tasks.append(Task(title=title, assignee=assignee, due_date=due_date))

    return tasks
