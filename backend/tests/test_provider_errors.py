"""STT・LLMプロバイダの失敗理由の伝え方を検証するユニットテスト。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from anthropic import APIConnectionError as AnthropicApiConnectionError
from anthropic import APIStatusError as AnthropicApiStatusError
from anthropic import AuthenticationError as AnthropicAuthenticationError
from anthropic import InternalServerError as AnthropicInternalServerError
from anthropic import RateLimitError as AnthropicRateLimitError
from httpx2 import RemoteProtocolError
from openai import APIConnectionError
from openai import AuthenticationError as OpenAiAuthenticationError
from openai import InternalServerError, RateLimitError

from app.llm import LlmConnectionError, LlmError
from app.llm.anthropic import ClaudeMeetingAnalyzer
from app.stt import SttConnectionError, SttError
from app.stt.openai import OpenAiSttProvider
from wav_fixtures import tone, write_float_wav


def _response(status_code: int) -> SimpleNamespace:
    """SDKの例外が必要とする最小限のHTTPレスポンスを作る。

    SDKの例外はレスポンスの ``request`` / ``status_code`` / ``headers`` を読む。
    openai 3.60以降は、秘密のヘッダを伏せるために ``request.headers`` と、
    リダイレクトの履歴 ``history`` / ``next_request`` も読む。
    HTTPクライアント(httpx / httpx2)はSDKの版で入れ替わるため、テストから直接は使わない。
    """
    return SimpleNamespace(
        status_code=status_code,
        headers={},
        history=[],
        next_request=None,
        request=SimpleNamespace(method="POST", headers={}),
    )


class OpenAiSttErrorTest(unittest.TestCase):
    """OpenAIの失敗理由を、利用者が次の行動を取れる文言へ変換する。"""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.audio_path = Path(self._temporary.name) / "recording.wav"
        write_float_wav(self.audio_path, tone(seconds=0.1))

    def _transcribe_raising(self, error: Exception) -> str:
        client = MagicMock()
        client.audio.transcriptions.create.side_effect = error
        with self.assertRaises(SttError) as raised:
            OpenAiSttProvider(client=client).transcribe(self.audio_path)
        return str(raised.exception)

    def test_reports_insufficient_quota(self) -> None:
        """残高不足は、レート制限と分けてクレジット不足として伝える。"""
        error = RateLimitError(
            "quota", response=_response(429), body={"error": {"code": "insufficient_quota"}}
        )

        self.assertIn("クレジット残高が不足しています", self._transcribe_raising(error))

    def test_reports_rate_limit_as_retryable(self) -> None:
        """一時的なレート制限は、待てば回復しうる失敗として、理由と一緒に伝える。"""
        error = RateLimitError(
            "slow down",
            response=_response(429),
            body={"error": {"code": "rate_limit_exceeded", "message": "Rate limit reached. Try again in 20s."}},
        )
        client = MagicMock()
        client.audio.transcriptions.create.side_effect = error

        with self.assertRaisesRegex(SttConnectionError, "レート制限.*Try again in 20s"):
            OpenAiSttProvider(client=client).transcribe(self.audio_path)

    def test_does_not_resend_when_the_credit_runs_out(self) -> None:
        """残高不足も同じ429で返るが、待っても戻らないため、送り直す失敗にはしない。"""
        error = RateLimitError("quota", response=_response(429), body={"error": {"code": "insufficient_quota"}})
        client = MagicMock()
        client.audio.transcriptions.create.side_effect = error

        with self.assertRaises(SttError) as raised:
            OpenAiSttProvider(client=client).transcribe(self.audio_path)

        self.assertNotIsInstance(raised.exception, SttConnectionError)

    def test_reports_invalid_api_key(self) -> None:
        """キーが拒否された場合は、設定を見直す案内を出す。"""
        error = OpenAiAuthenticationError("bad key", response=_response(401), body=None)

        self.assertIn("OPENAI_API_KEY", self._transcribe_raising(error))


    def test_reports_lost_connection_as_retryable(self) -> None:
        """接続できないときは、送り直せば回復しうる失敗として区別する。"""
        client = MagicMock()
        client.audio.transcriptions.create.side_effect = APIConnectionError(request=MagicMock())

        with self.assertRaises(SttConnectionError):
            OpenAiSttProvider(client=client).transcribe(self.audio_path)

    def test_reports_server_error_as_retryable(self) -> None:
        """OpenAI 側の一時的なエラー（5xx）は、待てば回復しうる失敗として、理由と一緒に伝える。"""
        error = InternalServerError(
            "overloaded", response=_response(503), body={"message": "The server is overloaded"}
        )
        client = MagicMock()
        client.audio.transcriptions.create.side_effect = error
        with self.assertRaisesRegex(SttConnectionError, "503.*The server is overloaded"):
            OpenAiSttProvider(client=client).transcribe(self.audio_path)

    def test_reports_connection_lost_while_streaming_as_retryable(self) -> None:
        """受信の途中で切れた場合（SDKの例外に包まれずに届く）も、送り直せる失敗にする。"""

        def broken_stream():
            raise RemoteProtocolError("peer closed connection")
            yield  # ジェネレーターにするため

        client = MagicMock()
        client.audio.transcriptions.create.return_value = broken_stream()

        with self.assertRaises(SttConnectionError):
            OpenAiSttProvider(client=client).transcribe(self.audio_path)


class ClaudeAnalyzerErrorTest(unittest.TestCase):
    """Anthropicの失敗理由を、利用者が次の行動を取れる文言へ変換する。"""

    def _error_from(self, error: Exception) -> LlmError:
        client = MagicMock()
        client.messages.create.side_effect = error
        analyzer = ClaudeMeetingAnalyzer(model="claude-test", client=client)
        with self.assertRaises(LlmError) as raised:
            analyzer.analyze("[A] 0.00s–1.00s: テストです")
        return raised.exception

    def _analyze_raising(self, error: Exception) -> str:
        return str(self._error_from(error))

    def test_reports_temporary_failures_as_retryable(self) -> None:
        """通信の切断・サーバーのエラー（混雑の529を含む）・レート制限は、待てば回復しうる失敗として理由と一緒に伝える。"""
        cases = {
            "通信が切れました": AnthropicApiConnectionError(request=MagicMock()),
            "529.*Overloaded": AnthropicInternalServerError(
                "overloaded", response=_response(529), body={"error": {"message": "Overloaded"}}
            ),
            "レート制限.*per minute": AnthropicRateLimitError(
                "slow down", response=_response(429), body={"error": {"message": "30,000 input tokens per minute"}}
            ),
        }
        for expected, error in cases.items():
            with self.subTest(expected=expected):
                raised = self._error_from(error)
                self.assertIsInstance(raised, LlmConnectionError)
                self.assertRegex(str(raised), expected)

    def test_does_not_resend_failures_that_waiting_cannot_fix(self) -> None:
        """残高不足やキーの誤りは待っても直らないため、送り直す失敗にはしない。"""
        for error in (
            AnthropicApiStatusError("Your credit balance is too low", response=_response(400), body=None),
            AnthropicAuthenticationError("bad key", response=_response(401), body=None),
        ):
            self.assertNotIsInstance(self._error_from(error), LlmConnectionError)

    def test_reports_insufficient_credit(self) -> None:
        """残高不足は、支払い設定を確認する案内として伝える。"""
        error = AnthropicApiStatusError(
            "Your credit balance is too low to access the Anthropic API",
            response=_response(400),
            body=None,
        )

        self.assertIn("クレジット残高が不足しています", self._analyze_raising(error))

    def test_reports_invalid_api_key(self) -> None:
        """キーが拒否された場合は、設定を見直す案内を出す。"""
        error = AnthropicAuthenticationError("bad key", response=_response(401), body=None)

        self.assertIn("ANTHROPIC_API_KEY", self._analyze_raising(error))

    def test_keeps_api_reason_for_other_errors(self) -> None:
        """分類していない失敗は、原因を絞り込めるようAPIの説明をそのまま残す。"""
        error = AnthropicApiStatusError(
            "overloaded", response=_response(529), body={"error": {"message": "Overloaded, retry later"}}
        )

        self.assertIn("Overloaded, retry later", self._analyze_raising(error))


class OpenAiSttStreamTest(unittest.TestCase):
    """ストリームで受け取った区間を組み立て、進み具合を伝えることを検証する。"""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.audio_path = Path(self._temporary.name) / "recording.wav"
        write_float_wav(self.audio_path, tone(seconds=0.1))

    def _transcribe(self, events: list[SimpleNamespace]) -> tuple[list, list[float]]:
        client = MagicMock()
        client.audio.transcriptions.create.return_value = iter(events)
        progress: list[float] = []
        segments = OpenAiSttProvider(client=client).transcribe(self.audio_path, on_progress=progress.append)
        self.assertTrue(client.audio.transcriptions.create.call_args.kwargs["stream"])
        # 自動判定で相づちが英語にならないよう、日本語を指定して送る。
        self.assertEqual(client.audio.transcriptions.create.call_args.kwargs["language"], "ja")
        return segments, progress

    def test_builds_segments_and_reports_progress(self) -> None:
        """区間が届くたびに組み立て、その終了時刻を進み具合として渡す。"""
        segments, progress = self._transcribe(
            [
                SimpleNamespace(type="transcript.text.segment", speaker="A", start=0.0, end=4.5, text="前半"),
                SimpleNamespace(type="transcript.text.segment", speaker="B", start=4.5, end=9.0, text="後半"),
                SimpleNamespace(type="transcript.text.done", text="前半後半"),
            ]
        )

        self.assertEqual([(s.speaker, s.start, s.end, s.text) for s in segments], [("A", 0.0, 4.5, "前半"), ("B", 4.5, 9.0, "後半")])
        self.assertEqual(progress, [4.5, 9.0])

    def test_rejects_text_without_speaker_segments(self) -> None:
        """本文だけで区間が無い応答は、発話なしと取り違えず失敗にする。"""
        with self.assertRaises(SttError):
            self._transcribe([SimpleNamespace(type="transcript.text.done", text="話者分離なしの本文")])

    def test_returns_empty_for_silence(self) -> None:
        """本文も区間も無ければ、発話なしとして空を返す。"""
        segments, progress = self._transcribe([SimpleNamespace(type="transcript.text.done", text="")])

        self.assertEqual((segments, progress), ([], []))


if __name__ == "__main__":
    unittest.main()
