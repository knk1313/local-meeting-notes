"""Claudeの構造化出力から会議分析結果を作る処理を検証するユニットテスト。"""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.llm import LlmError
from app.llm.anthropic import MAX_TOKENS, MEETING_ANALYSIS_SCHEMA, ClaudeMeetingAnalyzer


TRANSCRIPT = "[A] 0.00s–1.00s: テストです"


def _text_response(text: str, stop_reason: str = "end_turn") -> SimpleNamespace:
    """テキストのブロックを1つだけ持つ偽のレスポンスを作る。"""
    return SimpleNamespace(
        stop_reason=stop_reason,
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text=text),
        ],
    )


class ClaudeAnalyzerResponseTest(unittest.TestCase):
    """構造化出力のJSONを会議分析結果へ変換する。"""

    def _analyzer(self, response: SimpleNamespace) -> tuple[ClaudeMeetingAnalyzer, MagicMock]:
        client = MagicMock()
        client.messages.create.return_value = response
        return ClaudeMeetingAnalyzer(model="claude-test", client=client), client

    def test_requests_structured_output_without_forced_tool(self) -> None:
        """ツールを強制せず、スキーマ付きの構造化出力を十分な上限で頼む。"""
        payload = {"summary": [], "decisions": [], "open_questions": [], "tasks": []}
        analyzer, client = self._analyzer(_text_response(json.dumps(payload)))

        analyzer.analyze(TRANSCRIPT)

        kwargs = client.messages.create.call_args.kwargs
        self.assertNotIn("tool_choice", kwargs)
        self.assertEqual(kwargs["max_tokens"], MAX_TOKENS)
        self.assertEqual(
            kwargs["output_config"],
            {"format": {"type": "json_schema", "schema": MEETING_ANALYSIS_SCHEMA}},
        )

    def test_parses_json_text(self) -> None:
        """テキストのJSONから要約・決定事項・タスクを取り出す。"""
        payload = {
            "summary": ["リリースは来週にする"],
            "decisions": ["来週リリースする"],
            "open_questions": [],
            "tasks": [{"title": "告知文を書く", "assignee": "田中", "due_date": None}],
        }
        analyzer, _ = self._analyzer(_text_response(json.dumps(payload, ensure_ascii=False)))

        analysis = analyzer.analyze(TRANSCRIPT)

        self.assertEqual(analysis.summary, ["リリースは来週にする"])
        self.assertEqual(analysis.decisions, ["来週リリースする"])
        self.assertEqual(analysis.tasks[0].title, "告知文を書く")
        self.assertEqual(analysis.tasks[0].assignee, "田中")
        self.assertIsNone(analysis.tasks[0].due_date)

    def test_parses_inferred_title_and_participants(self) -> None:
        """推定した会議名と参加者を取り出し、空の名前は除く。"""
        payload = {
            "title": " 新機能の仕様確認 ",
            "participants": ["田中", " ", "佐藤"],
            "summary": [],
            "decisions": [],
            "open_questions": [],
            "tasks": [],
        }
        analyzer, _ = self._analyzer(_text_response(json.dumps(payload, ensure_ascii=False)))

        analysis = analyzer.analyze(TRANSCRIPT)

        self.assertEqual(analysis.title, "新機能の仕様確認")
        self.assertEqual(analysis.participants, ["田中", "佐藤"])

    def test_treats_missing_or_empty_title_as_not_inferred(self) -> None:
        """会議名が空や欠落でも要約は捨てず、推定できなかったものとして扱う。"""
        for title in ("", None):
            payload = {"title": title, "summary": ["確認した"], "decisions": [], "open_questions": [], "tasks": []}
            analyzer, _ = self._analyzer(_text_response(json.dumps(payload, ensure_ascii=False)))

            analysis = analyzer.analyze(TRANSCRIPT)

            self.assertIsNone(analysis.title)
            self.assertEqual(analysis.participants, [])
            self.assertEqual(analysis.summary, ["確認した"])

    def test_requires_title_and_participants_in_schema(self) -> None:
        """構造化出力で会議名と参加者も必ず返させる。"""
        self.assertIn("title", MEETING_ANALYSIS_SCHEMA["required"])
        self.assertIn("participants", MEETING_ANALYSIS_SCHEMA["required"])

    def test_reports_truncated_response(self) -> None:
        """上限で切れた応答は、JSONの失敗ではなく長さの問題として伝える。"""
        analyzer, _ = self._analyzer(_text_response('{"summary": [', stop_reason="max_tokens"))

        with self.assertRaises(LlmError) as raised:
            analyzer.analyze(TRANSCRIPT)
        self.assertIn("長さの上限", str(raised.exception))

    def test_reports_refusal(self) -> None:
        """分析を断られた場合は、その旨を伝える。"""
        analyzer, _ = self._analyzer(_text_response("", stop_reason="refusal"))

        with self.assertRaises(LlmError) as raised:
            analyzer.analyze(TRANSCRIPT)
        self.assertIn("断りました", str(raised.exception))

    def test_reports_invalid_json(self) -> None:
        """JSONとして読めない応答は、会議分析の失敗として伝える。"""
        analyzer, _ = self._analyzer(_text_response("not json"))

        with self.assertRaises(LlmError) as raised:
            analyzer.analyze(TRANSCRIPT)
        self.assertIn("JSON", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
