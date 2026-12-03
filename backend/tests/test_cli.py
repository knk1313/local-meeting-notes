"""会議ノート生成CLIのユニットテスト。"""

from __future__ import annotations

import argparse
import os
import tempfile
import time
import unittest
from threading import Barrier
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from app.cli import (
    EXIT_FAILED,
    _transcribe_audio,
    EXIT_NO_SPEECH,
    RECORDING_FILENAME,
    TRANSCRIPT_FILENAME,
    NoSpeechError,
    build_note_parser,
    build_record_parser,
    ask_missing_meeting_info,
    format_transcript,
    main,
    resolve_meeting_time,
    run_note,
    run_pipeline,
    run_record,
)
from app.audio import AudioRecorder
from app.audio.split import AudioPart
from app.llm import LlmError, MeetingAnalysis, Task
from app.settings import settings
from app.stt import ProgressCallback, Segment, SttConnectionError, SttError, SttProvider
from wav_fixtures import silence, tone, write_float_wav


class FakeSttProvider(SttProvider):
    """外部APIを呼ばずに文字起こし結果を返すテスト用プロバイダ。"""

    def transcribe(self, path: Path, *, on_progress: ProgressCallback | None = None) -> list[Segment]:
        """固定の話者ラベル付き文字起こしを返す。"""
        return [
            Segment(speaker="A", start=0.0, end=1.25, text="次回までに資料を作成します。"),
            Segment(speaker="B", start=1.5, end=2.0, text="確認しました。"),
        ]


class FakeAnalyzer:
    """外部APIを呼ばずに会議分析結果を返すテスト用分析器。"""

    def __init__(self) -> None:
        self.transcripts: list[str] = []

    def analyze(self, transcript: str) -> MeetingAnalysis:
        """受け取った文字起こしを記録し、固定の会議分析結果を返す。"""
        self.transcripts.append(transcript)
        return MeetingAnalysis(
            summary=["資料作成について確認した。"],
            decisions=["次回までに資料を作成する。"],
            open_questions=[],
            tasks=[Task(title="資料を作成する", assignee="A", due_date="次回会議")],
        )


class FixedAnalyzer:
    """推定した会議名・参加者を含む、固定の会議分析結果を返すテスト用分析器。"""

    def __init__(self, *, title: str | None, participants: list[str]) -> None:
        self._title = title
        self._participants = participants

    def analyze(self, transcript: str) -> MeetingAnalysis:
        """要約は空のまま、推定した会議名と参加者だけを返す。"""
        return MeetingAnalysis(
            summary=[], decisions=[], open_questions=[], tasks=[], title=self._title, participants=self._participants
        )


class InterruptedRecorder(AudioRecorder):
    """途中まで録音したところで、キャプチャ中断により異常終了する録音器。"""

    def record(self, output_dir: Path, block_seconds: int) -> int:
        """発話のある録音を残したまま異常終了する。"""
        output_dir.mkdir(parents=True, exist_ok=True)
        write_float_wav(output_dir / RECORDING_FILENAME, tone())
        return 3

    @property
    def last_error(self) -> str | None:
        """キャプチャが中断された理由を返す。"""
        return "録音が中断されました: 取り込みを行うディスプレイまたはウインドウが見つかりませんでした"


class FailingRecorder(AudioRecorder):
    """録音を開始できずに終了する録音器。"""

    def record(self, output_dir: Path, block_seconds: int) -> int:
        """音声を残さずに失敗する。"""
        return 1

    @property
    def last_error(self) -> str | None:
        """ヘルパーが出力した失敗理由を返す。"""
        return "録音を開始できませんでした: 画面収録の許可がありません"


class FakeRecorder(AudioRecorder):
    """録音を起動せず、受け取った設定を記録するテスト用録音器。"""

    def __init__(self) -> None:
        self.output_dir: Path | None = None
        self.block_seconds: int | None = None

    def record(self, output_dir: Path, block_seconds: int) -> int:
        """受け取った録音設定を保存し、音声を残さず成功終了する。"""
        self.output_dir = output_dir
        self.block_seconds = block_seconds
        return 0


class NeverCalledRecorder(AudioRecorder):
    """呼び出されてはいけないテスト用録音器。"""

    def record(self, output_dir: Path, block_seconds: int) -> int:
        """設定不足のまま録音が始まったことを検知する。"""
        raise AssertionError("設定が足りない場合は、録音を始めてはいけない。")


class NeverCalledAnalyzer:
    """呼び出されてはいけないテスト用の要約器。"""

    def analyze(self, transcript: str) -> MeetingAnalysis:
        """要約を呼ばない指定なのに呼ばれたことを検知する。"""
        raise AssertionError("文字起こしで止める指定では、要約を呼んではいけない。")


class FakeMeetingRecorder(AudioRecorder):
    """発話のある録音を1ファイル残すテスト用録音器。"""

    def record(self, output_dir: Path, block_seconds: int) -> int:
        """会議全体の音声を書き出して正常終了する。"""
        output_dir.mkdir(parents=True, exist_ok=True)
        write_float_wav(output_dir / RECORDING_FILENAME, tone())
        return 0


class SilentRecorder(AudioRecorder):
    """発話が含まれない録音を残すテスト用録音器。"""

    def record(self, output_dir: Path, block_seconds: int) -> int:
        """無音だけの音声を書き出して正常終了する。"""
        output_dir.mkdir(parents=True, exist_ok=True)
        write_float_wav(output_dir / RECORDING_FILENAME, silence())
        return 0


class RecordingSttProvider(SttProvider):
    """呼び出し順を保持するテスト用STTプロバイダ。"""

    def __init__(self) -> None:
        self.paths: list[Path] = []

    def transcribe(self, path: Path, *, on_progress: ProgressCallback | None = None) -> list[Segment]:
        """ファイル名に応じた文字起こし結果を返す。"""
        self.paths.append(path)
        return [Segment(speaker="A", start=0.0, end=1.0, text=path.stem)]


class SilentSttProvider(SttProvider):
    """発話を検出できなかった場合を再現するテスト用STTプロバイダ。"""

    def transcribe(self, path: Path, *, on_progress: ProgressCallback | None = None) -> list[Segment]:
        """文字起こし結果なしを返す。"""
        return []


class SecondPartFailingSttProvider(SttProvider):
    """2本目の断片で失敗するテスト用STTプロバイダ。"""

    def __init__(self) -> None:
        self.calls = 0

    def transcribe(self, path: Path, *, on_progress: ProgressCallback | None = None) -> list[Segment]:
        """1本目だけ成功し、以降は失敗する。"""
        self.calls += 1
        if self.calls > 1:
            raise SttError("OpenAIのクレジット残高が不足しています。")
        return [Segment(speaker="A", start=0.0, end=1.0, text="前半")]


class FailingSttProvider(SttProvider):
    """STT呼び出しが失敗する場合を再現するテスト用STTプロバイダ。"""

    def transcribe(self, path: Path, *, on_progress: ProgressCallback | None = None) -> list[Segment]:
        """常に失敗する。"""
        raise SttError("OpenAI の文字起こしに失敗しました")


class DisconnectingSttProvider(SttProvider):
    """最初の数回だけ通信が切れるテスト用STTプロバイダ。"""

    def __init__(self, failures: int, error: SttError | None = None) -> None:
        self.failures = failures
        self.error = error if error is not None else SttConnectionError("OpenAI との通信が切れました")
        self.calls = 0

    def transcribe(self, path: Path, *, on_progress: ProgressCallback | None = None) -> list[Segment]:
        """``failures`` 回までは失敗し、それ以降は成功する。"""
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error
        return [Segment(speaker="A", start=0.0, end=1.0, text="再開後の発言")]


class CliTest(unittest.TestCase):
    """CLIの一気通貫処理を検証する。"""

    def test_format_transcript(self) -> None:
        """話者と時刻を含む文字起こし本文を生成できる。"""
        transcript = format_transcript(
            [Segment(speaker="A", start=0.0, end=1.25, text=" 発言です ")]
        )
        self.assertEqual(transcript, "[A] 0.00s–1.25s: 発言です")

    def test_record_parser_accepts_meeting_metadata(self) -> None:
        """録音コマンドは会議ノート用のメタデータを受け付ける。"""
        args = build_record_parser().parse_args(
            ["--title", "定例MTG", "--participant", "田中", "--tag", "project-a", "--keep-transcript"]
        )
        self.assertEqual(args.title, "定例MTG")
        self.assertEqual(args.participants, ["田中"])
        self.assertEqual(args.tags, ["project-a"])
        self.assertTrue(args.keep_transcript)

    def test_run_record_resolves_timestamped_output_below_project_root(self) -> None:
        """既定の録音出力先をリポジトリ直下の日時付きディレクトリへ解決する。"""
        recorder = FakeRecorder()
        # 実行中の録音を消さないよう、削除処理だけ差し替える。
        self.enterContext(patch("app.cli._discard_recording"))
        args = argparse.Namespace(title=None, participants=[], tags=[], keep_transcript=False, transcribe_only=False)

        with patch("app.cli.settings", replace(settings, recording_block_seconds=20)):
            # 録音前の設定検査が実行する人の .env を読まないよう、STT と要約器も差し替える。
            exit_code = run_record(args, recorder=recorder, stt_provider=FakeSttProvider(), analyzer=FakeAnalyzer())

        # チャンクが1つも出ないまま停止した録音は、ノートを作らず破棄する。
        self.assertEqual(exit_code, EXIT_NO_SPEECH)
        self.assertIsNotNone(recorder.output_dir)
        self.assertEqual(recorder.output_dir.parent, Path(__file__).resolve().parents[2] / "data")
        self.assertRegex(recorder.output_dir.name, r"^recordings_\d{14}$")
        self.assertEqual(recorder.block_seconds, 20)

    def test_run_pipeline_writes_note_and_debug_transcript(self) -> None:
        """API層を差し替え、一気通貫でMarkdownとデバッグ用文字起こしを保存できる。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory)
            args = argparse.Namespace(
                audio_path=Path("sample.m4a"),
                title="定例MTG",
                participants=["田中"],
                tags=["project-a"],
                keep_transcript=True,
                transcribe_only=False,
            )
            output_path = run_pipeline(
                args,
                stt_provider=FakeSttProvider(),
                analyzer=FakeAnalyzer(),
                notes_dir=notes_dir,
            )
            self.assertTrue(output_path.is_file())
            self.assertEqual(output_path.parent.parent, notes_dir / "summaries")
            self.assertIn("title: \"定例MTG\"", output_path.read_text(encoding="utf-8"))
            # 文字起こしは要約と同じファイルにも同じディレクトリにも置かず、transcripts/ の同じ月へ分ける。
            transcripts = list((notes_dir / "transcripts").rglob("*.transcript.txt"))
            self.assertEqual(len(transcripts), 1)
            self.assertEqual(transcripts[0].parent.name, output_path.parent.name)
            self.assertNotIn("確認しました。", output_path.read_text(encoding="utf-8"))

    def test_run_record_stops_before_recording_without_stt_key(self) -> None:
        """STTのキーが無い場合は、録音を始める前に止める。"""
        args = argparse.Namespace(title="設定テスト", participants=[], tags=[], keep_transcript=False, transcribe_only=False)

        with patch("app.cli.settings", replace(settings, openai_api_key=None)):
            with self.assertRaises(SttError) as raised:
                run_record(args, recorder=NeverCalledRecorder(), analyzer=FakeAnalyzer())

        self.assertIn("OPENAI_API_KEY", str(raised.exception))

    def test_run_record_stops_before_recording_without_llm_key(self) -> None:
        """要約用のキーが無い場合も、録音を始める前に止める。"""
        args = argparse.Namespace(title="設定テスト", participants=[], tags=[], keep_transcript=False, transcribe_only=False)

        with patch("app.llm.anthropic.settings", replace(settings, anthropic_api_key=None)):
            with self.assertRaises(LlmError) as raised:
                run_record(args, recorder=NeverCalledRecorder(), stt_provider=FakeSttProvider())

        self.assertIn("ANTHROPIC_API_KEY", str(raised.exception))

    def test_run_pipeline_stops_before_transcribing_without_stt_key(self) -> None:
        """音声ファイルからの生成でも、STTのキーが無ければ録音の経路と同じ案内で止める。"""
        args = argparse.Namespace(
            audio_path=Path("sample.m4a"), title=None, participants=[], tags=[], keep_transcript=False, transcribe_only=False
        )

        with patch("app.cli.settings", replace(settings, openai_api_key=None)):
            with self.assertRaises(SttError) as raised:
                run_pipeline(args, analyzer=FakeAnalyzer())

        self.assertIn("OPENAI_API_KEY", str(raised.exception))

    def test_run_pipeline_stops_before_transcribing_without_llm_key(self) -> None:
        """要約用のキーが無い場合は、料金のかかる文字起こしを始める前に止める。"""
        provider = RecordingSttProvider()
        args = argparse.Namespace(
            audio_path=Path("sample.m4a"), title=None, participants=[], tags=[], keep_transcript=False, transcribe_only=False
        )

        with patch("app.llm.anthropic.settings", replace(settings, anthropic_api_key=None)):
            with self.assertRaises(LlmError) as raised:
                run_pipeline(args, stt_provider=provider)

        self.assertIn("ANTHROPIC_API_KEY", str(raised.exception))
        self.assertEqual(provider.paths, [])

    def test_run_note_stops_without_llm_key(self) -> None:
        """保存済みの文字起こしからの生成でも、要約用のキーが無ければ同じ案内で止める。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            transcript_path = Path(temporary_directory) / TRANSCRIPT_FILENAME
            transcript_path.write_text("[A] 0.00s–1.00s: 設定テストです\n", encoding="utf-8")
            args = build_note_parser().parse_args([str(transcript_path)])

            with patch("app.llm.anthropic.settings", replace(settings, anthropic_api_key=None)):
                with self.assertRaises(LlmError) as raised:
                    run_note(args)

        self.assertIn("ANTHROPIC_API_KEY", str(raised.exception))

    def test_run_pipeline_does_not_send_silent_file_to_stt(self) -> None:
        """発話の無い音声ファイルはSTTへ送らず止める。利用者のファイルは消さない。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "silent.wav"
            write_float_wav(path, silence())
            provider = RecordingSttProvider()
            args = argparse.Namespace(
                audio_path=path, title=None, participants=[], tags=[], keep_transcript=False, transcribe_only=False
            )

            with self.assertRaises(NoSpeechError):
                run_pipeline(args, stt_provider=provider, analyzer=FakeAnalyzer())

            self.assertEqual(provider.paths, [])
            self.assertTrue(path.is_file())

    def test_main_reports_silent_file_as_no_speech(self) -> None:
        """発話の無い音声ファイルは、録音の経路と同じ終了コードで伝え、tracebackを出さない。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "silent.wav"
            write_float_wav(path, silence())

            with (
                patch("app.cli.settings", replace(settings, openai_api_key="test-key")),
                patch("app.cli.create_default_analyzer", MagicMock()),
                # 端末から実行しても入力待ちで止まらないよう、尋ねる処理を素通りさせる。
                patch("app.cli.sys.stdin.isatty", return_value=False),
            ):
                exit_code = main([str(path)])

        self.assertEqual(exit_code, EXIT_NO_SPEECH)

    def test_shows_what_it_is_waiting_for_while_the_api_responds(self) -> None:
        """API の応答待ちの間は、待っている理由が分かる表示を出したままにする。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "recording.wav"
            write_float_wav(path, tone(seconds=0.2))
            statuses: list[str] = []
            shown_while_waiting: list[str] = []

            class WatchingSttProvider(SttProvider):
                """呼び出された時点で表示されているステータスを記録する。"""

                def transcribe(self, audio_path: Path, *, on_progress: ProgressCallback | None = None) -> list[Segment]:
                    shown_while_waiting.append(statuses[-1])
                    return [Segment(speaker="A", start=0.0, end=1.0, text="発言")]

            _transcribe_audio(path, WatchingSttProvider(), report_status=statuses.append)

            self.assertEqual(
                shown_while_waiting,
                ["文字起こしAPIへ送信中... 完了まで数分かかることがあります"],
            )

    def test_transcribes_parts_concurrently_and_keeps_their_order(self) -> None:
        """分割した断片は同時に送り、結果と通知は元の順序で扱う。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "recording.wav"
            write_float_wav(path, tone(seconds=0.2))
            statuses: list[str] = []
            shown_while_waiting: list[str] = []
            both_started = Barrier(2, timeout=5)

            class ConcurrentSttProvider(SttProvider):
                """2本が同時に呼ばれたことを確かめ、2本目を先に返す。"""

                def transcribe(self, audio_path: Path, *, on_progress: ProgressCallback | None = None) -> list[Segment]:
                    shown_while_waiting.append(statuses[-1])
                    both_started.wait()  # 直列なら2本目が来ず、ここで待ち続ける
                    if audio_path.name.endswith("-01.wav"):
                        time.sleep(0.05)
                    return [Segment(speaker="A", start=0.0, end=1.0, text=audio_path.stem)]

            def split(source: Path, *, parts_dir: Path, **_keywords: object) -> list[AudioPart]:
                parts_dir.mkdir(parents=True, exist_ok=True)
                first = parts_dir / "recording-01.wav"
                second = parts_dir / "recording-02.wav"
                write_float_wav(first, tone(seconds=0.1))
                write_float_wav(second, tone(seconds=0.1))
                return [AudioPart(path=first, start_seconds=0.0), AudioPart(path=second, start_seconds=600.0)]

            received: list[list[Segment]] = []
            with patch("app.cli.split_for_transcription", side_effect=split):
                segments = _transcribe_audio(
                    path, ConcurrentSttProvider(), report_status=statuses.append, on_part=received.append
                )

            self.assertEqual(
                shown_while_waiting,
                ["文字起こしAPIへ送信中... (2本を並行して処理) 完了まで数分かかることがあります"] * 2,
            )
            # 2本目が先に終わっても、結果は1本目から順に並ぶ。
            self.assertEqual([segment.text for segment in segments], ["recording-01", "recording-02"])
            self.assertEqual([part[0].start for part in received], [0.0, 600.0])
            self.assertTrue(any(status.startswith("文字起こし完了 (1/2)") for status in statuses))

    def test_run_record_transcribes_whole_recording_and_writes_note(self) -> None:
        """録音停止後、会議全体の音声を1回だけ文字起こししてノートを生成する。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            recording_dir = temporary_path / "recording"
            notes_dir = temporary_path / "notes"
            provider = RecordingSttProvider()
            analyzer = FakeAnalyzer()
            args = argparse.Namespace(title="一括文字起こし", participants=[], tags=[], keep_transcript=False, transcribe_only=False)

            with patch("app.cli._resolve_recording_output_dir", return_value=recording_dir):
                exit_code = run_record(
                    args,
                    recorder=FakeMeetingRecorder(),
                    stt_provider=provider,
                    analyzer=analyzer,
                    notes_dir=notes_dir,
                )

            self.assertEqual(exit_code, 0)
            self.assertEqual([path.name for path in provider.paths], [RECORDING_FILENAME])
            self.assertEqual(analyzer.transcripts, ["[A] 0.00s–1.00s: recording"])
            note = next(notes_dir.rglob("*.md")).read_text(encoding="utf-8")
            self.assertNotIn("## 文字起こし", note)

    def test_run_record_keeps_transcript_before_summarizing(self) -> None:
        """要約が失敗しても作り直せるよう、文字起こしを録音ディレクトリへ残す。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            recording_dir = temporary_path / "recording"
            args = argparse.Namespace(title="保存テスト", participants=[], tags=[], keep_transcript=False, transcribe_only=False)

            with patch("app.cli._resolve_recording_output_dir", return_value=recording_dir):
                run_record(
                    args,
                    recorder=FakeMeetingRecorder(),
                    stt_provider=RecordingSttProvider(),
                    analyzer=FakeAnalyzer(),
                    notes_dir=temporary_path / "notes",
                )

            transcript = (recording_dir / TRANSCRIPT_FILENAME).read_text(encoding="utf-8")
            self.assertEqual(transcript.splitlines(), ["[A] 0.00s–1.00s: recording"])

    def test_run_record_offsets_timestamps_of_later_parts(self) -> None:
        """分割して文字起こしした場合も、時刻は録音全体の位置に揃える。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            recording_dir = temporary_path / "recording"
            args = argparse.Namespace(title="分割テスト", participants=[], tags=[], keep_transcript=False, transcribe_only=False)

            def split(path: Path, **_keywords: object) -> list[AudioPart]:
                return [AudioPart(path=path, start_seconds=0.0), AudioPart(path=path, start_seconds=600.0)]

            with (
                patch("app.cli._resolve_recording_output_dir", return_value=recording_dir),
                patch("app.cli.split_for_transcription", side_effect=split),
            ):
                run_record(
                    args,
                    recorder=FakeMeetingRecorder(),
                    stt_provider=RecordingSttProvider(),
                    analyzer=FakeAnalyzer(),
                    notes_dir=temporary_path / "notes",
                )

            transcript = (recording_dir / TRANSCRIPT_FILENAME).read_text(encoding="utf-8")
            self.assertEqual(
                transcript.splitlines(),
                ["[A] 0.00s–1.00s: recording", "[A] 600.00s–601.00s: recording"],
            )

    def test_run_record_keeps_transcript_of_finished_parts_on_failure(self) -> None:
        """分割の途中で失敗しても、成功した断片の文字起こしは残して案内する。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            recording_dir = temporary_path / "recording"
            statuses: list[str] = []
            args = argparse.Namespace(title="途中失敗テスト", participants=[], tags=[], keep_transcript=False, transcribe_only=False)

            def split(path: Path, **_keywords: object) -> list[AudioPart]:
                return [AudioPart(path=path, start_seconds=0.0), AudioPart(path=path, start_seconds=600.0)]

            with (
                patch("app.cli._resolve_recording_output_dir", return_value=recording_dir),
                patch("app.cli.split_for_transcription", side_effect=split),
            ):
                exit_code = run_record(
                    args,
                    recorder=FakeMeetingRecorder(),
                    stt_provider=SecondPartFailingSttProvider(),
                    analyzer=FakeAnalyzer(),
                    notes_dir=temporary_path / "notes",
                    on_status=statuses.append,
                )

            self.assertEqual(exit_code, EXIT_FAILED)
            transcript_path = recording_dir / TRANSCRIPT_FILENAME
            self.assertEqual(transcript_path.read_text(encoding="utf-8").splitlines(), ["[A] 0.00s–1.00s: 前半"])
            self.assertIn("クレジット残高が不足しています", statuses[-1])
            self.assertIn(f"python -m app note {transcript_path}", statuses[-1])
            self.assertTrue((recording_dir / RECORDING_FILENAME).is_file())

    def test_run_record_writes_note_when_recording_is_interrupted(self) -> None:
        """録音が途中で切れても、取得できた音声から会議ノートを作る。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            notes_dir = temporary_path / "notes"
            statuses: list[str] = []
            args = argparse.Namespace(title="中断テスト", participants=[], tags=[], keep_transcript=False, transcribe_only=False)

            with patch("app.cli._resolve_recording_output_dir", return_value=temporary_path / "recording"):
                exit_code = run_record(
                    args,
                    recorder=InterruptedRecorder(),
                    stt_provider=RecordingSttProvider(),
                    analyzer=FakeAnalyzer(),
                    notes_dir=notes_dir,
                    on_status=statuses.append,
                )

            self.assertEqual(exit_code, 0)
            self.assertTrue(next(notes_dir.rglob("*.md")).is_file())
            # 理由は録音ヘルパーが表示済みなので、画面には続きだけを出す。
            self.assertIn("録音は途中で終了しましたが、取得できた0分00秒ぶんから会議ノートを作成します。", statuses)

    def test_run_record_reports_recorder_failure_reason(self) -> None:
        """録音ヘルパーが失敗した場合は、終了コードではなく理由を伝える。"""
        exit_code, statuses, _, _ = self._run_record(FailingRecorder(), FakeSttProvider())

        self.assertEqual(exit_code, EXIT_FAILED)
        self.assertEqual(statuses[-1], "録音に失敗しました: 録音を開始できませんでした: 画面収録の許可がありません")

    def test_run_record_discards_silent_recording(self) -> None:
        """発話が無い録音はSTTへ送らず、録音データごと破棄する。"""
        provider = RecordingSttProvider()
        exit_code, statuses, notes_dir, recording_dir = self._run_record(SilentRecorder(), provider)

        self.assertEqual(exit_code, EXIT_NO_SPEECH)
        self.assertEqual(provider.paths, [])
        self.assertEqual(statuses[-1], "発話を検出できませんでした。会議ノートは作成せず、録音データは破棄しました。")
        self.assertFalse(notes_dir.exists())
        self.assertFalse(recording_dir.exists())

    def test_run_record_discards_recording_without_speech(self) -> None:
        """文字起こし結果が空の場合も、会議ノートを作らず録音データを破棄する。"""
        exit_code, statuses, notes_dir, recording_dir = self._run_record(FakeMeetingRecorder(), SilentSttProvider())

        self.assertEqual(exit_code, EXIT_NO_SPEECH)
        self.assertEqual(statuses[-1], "発話を検出できませんでした。会議ノートは作成せず、録音データは破棄しました。")
        self.assertFalse(notes_dir.exists())
        self.assertFalse(recording_dir.exists())

    @patch("app.cli.RETRY_DELAYS_SECONDS", (0, 0))
    def test_resends_after_connection_is_lost(self) -> None:
        """スリープなどで通信が切れても、送り直して文字起こしを完了させる。"""
        provider = DisconnectingSttProvider(failures=2)

        exit_code, statuses, notes_dir, recording_dir = self._run_record(FakeMeetingRecorder(), provider)

        self.assertEqual(exit_code, 0)
        self.assertEqual(provider.calls, 3)
        self.assertTrue(any("後に送り直します" in status for status in statuses))
        self.assertTrue(any(notes_dir.rglob("*.md")))
        self.assertIn("再開後の発言", (recording_dir / TRANSCRIPT_FILENAME).read_text(encoding="utf-8"))

    @patch("app.cli.RETRY_DELAYS_SECONDS", (0, 0))
    def test_gives_up_when_connection_does_not_come_back(self) -> None:
        """送り直しても通信が戻らなければ、録音を残して失敗にする。"""
        provider = DisconnectingSttProvider(failures=10)

        exit_code, statuses, _notes_dir, recording_dir = self._run_record(FakeMeetingRecorder(), provider)

        self.assertEqual(exit_code, EXIT_FAILED)
        self.assertEqual(provider.calls, 3)
        self.assertIn("2回送り直しましたが", statuses[-1])
        self.assertTrue((recording_dir / RECORDING_FILENAME).is_file())

    @patch("app.cli.RETRY_DELAYS_SECONDS", (0, 0))
    def test_does_not_resend_failures_that_waiting_cannot_fix(self) -> None:
        """残高不足などは待っても直らないため、送り直さずにすぐ止める。"""
        provider = DisconnectingSttProvider(failures=10, error=SttError("クレジット残高が不足しています"))

        exit_code, _statuses, _notes_dir, _recording_dir = self._run_record(FakeMeetingRecorder(), provider)

        self.assertEqual(exit_code, EXIT_FAILED)
        self.assertEqual(provider.calls, 1)

    @patch("app.cli.RETRY_DELAYS_SECONDS", (60,))
    def test_stops_waiting_to_resend_when_another_part_fails(self) -> None:
        """他の断片が失敗したら、送り直しの待ちをやめてすぐに終わる。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "recording.wav"
            write_float_wav(path, tone(seconds=0.2))

            class FirstFailsSecondDisconnects(SttProvider):
                """1本目は待っても直らない失敗、2本目は通信の切断にする。"""

                def transcribe(self, audio_path: Path, *, on_progress: ProgressCallback | None = None) -> list[Segment]:
                    if audio_path.name.endswith("-01.wav"):
                        time.sleep(0.05)  # 2本目が送り直しの待ちに入ってから失敗させる
                        raise SttError("クレジット残高が不足しています")
                    raise SttConnectionError("OpenAI との通信が切れました")

            def split(source: Path, *, parts_dir: Path, **_keywords: object) -> list[AudioPart]:
                parts_dir.mkdir(parents=True, exist_ok=True)
                first = parts_dir / "recording-01.wav"
                second = parts_dir / "recording-02.wav"
                write_float_wav(first, tone(seconds=0.1))
                write_float_wav(second, tone(seconds=0.1))
                return [AudioPart(path=first, start_seconds=0.0), AudioPart(path=second, start_seconds=600.0)]

            started = time.monotonic()
            with patch("app.cli.split_for_transcription", side_effect=split):
                with self.assertRaises(SttError):
                    _transcribe_audio(path, FirstFailsSecondDisconnects(), report_status=lambda _message: None)

            # 一時ディレクトリの片付けも含め、60秒の待ちを最後まで待たずに戻る。
            self.assertLess(time.monotonic() - started, 5)

    def test_run_record_keeps_recording_when_transcription_fails(self) -> None:
        """文字起こしに失敗したときは、再試行できるよう録音データを残す。"""
        exit_code, statuses, notes_dir, recording_dir = self._run_record(FakeMeetingRecorder(), FailingSttProvider())

        self.assertEqual(exit_code, EXIT_FAILED)
        self.assertIn("文字起こしに失敗しました", statuses[-1])
        self.assertIn(RECORDING_FILENAME, statuses[-1])
        self.assertFalse(notes_dir.exists())
        self.assertTrue((recording_dir / RECORDING_FILENAME).is_file())

    def _run_record(self, recorder: AudioRecorder, provider: SttProvider) -> tuple[int, list[str], Path, Path]:
        """録音ディレクトリとノート出力先を一時領域に向けて録音処理を実行する。"""
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        temporary_path = Path(temporary_directory.name)
        recording_dir = temporary_path / "recording"
        notes_dir = temporary_path / "notes"
        statuses: list[str] = []
        args = argparse.Namespace(title="テスト", participants=[], tags=[], keep_transcript=False, transcribe_only=False)

        with patch("app.cli._resolve_recording_output_dir", return_value=recording_dir):
            exit_code = run_record(
                args,
                recorder=recorder,
                stt_provider=provider,
                analyzer=FakeAnalyzer(),
                notes_dir=notes_dir,
                on_status=statuses.append,
            )

        return exit_code, statuses, notes_dir, recording_dir

    def test_run_note_rebuilds_note_from_saved_transcript(self) -> None:
        """保存済みの文字起こしから会議ノートを作り直せる。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            transcript_path = temporary_path / TRANSCRIPT_FILENAME
            transcript_path.write_text("[A] 0.00s–1.00s: 復旧テストです\n", encoding="utf-8")
            args = build_note_parser().parse_args([str(transcript_path), "--title", "復旧した会議"])

            analyzer = FakeAnalyzer()
            note_path = run_note(args, analyzer=analyzer, notes_dir=temporary_path / "notes")

            self.assertIn("復旧した会議", note_path.read_text(encoding="utf-8"))
            self.assertEqual(analyzer.transcripts, ["[A] 0.00s–1.00s: 復旧テストです"])

    def test_run_note_saves_under_the_meeting_date_not_today(self) -> None:
        """数日前の録音の文字起こしを今日要約しても、録音した日の月・日付で保存する。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            recording_dir = temporary_path / "data" / "recordings_20260912103000"
            recording_dir.mkdir(parents=True)
            transcript_path = recording_dir / TRANSCRIPT_FILENAME
            transcript_path.write_text("[A] 0.00s–1.00s: 9月の会議\n", encoding="utf-8")
            args = build_note_parser().parse_args([str(transcript_path), "--title", "9月の定例"])

            note_path = run_note(args, analyzer=FakeAnalyzer(), notes_dir=temporary_path / "notes")

            self.assertEqual(note_path, temporary_path / "notes" / "summaries" / "2026-09" / "2026-09-12-9月の定例.md")
            self.assertIn("date: 2026-09-12", note_path.read_text(encoding="utf-8"))

    def test_run_note_reads_date_from_transcript_saved_with_transcribe_only(self) -> None:
        """``--transcribe-only`` で保存した文字起こしは、ファイル名の日付を会議の日付にする。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            transcript_path = temporary_path / "2026-11-28-週次.transcript.txt"
            transcript_path.write_text("[A] 0.00s–1.00s: 発言\n", encoding="utf-8")
            args = build_note_parser().parse_args([str(transcript_path), "--title", "週次"])

            note_path = run_note(args, analyzer=FakeAnalyzer(), notes_dir=temporary_path / "notes")

            self.assertEqual(note_path.parent, temporary_path / "notes" / "summaries" / "2026-11")
            self.assertEqual(note_path.name, "2026-11-28-週次.md")

    def test_date_option_overrides_detected_date(self) -> None:
        """``--date`` を指定すれば、録音から判断した日付より優先する。"""
        args = build_note_parser().parse_args(["data/recordings_20260912103000/transcript.txt", "--date", "2026-09-11"])

        meeting_time = resolve_meeting_time(args, args.transcript_path)

        self.assertEqual(meeting_time.date, date(2026, 9, 11))
        self.assertTrue(meeting_time.certain)

    def test_date_option_rejects_invalid_value(self) -> None:
        """``--date`` に日付でない値を渡したら、引数の誤りとして止める。"""
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            build_note_parser().parse_args(["transcript.txt", "--date", "9月12日"])

    def test_meeting_time_uses_recording_start_and_its_time_for_default_title(self) -> None:
        """録音ディレクトリ名から、録音を始めた日時を読み取る。"""
        args = argparse.Namespace(title=None, participants=[], tags=[], keep_transcript=False, transcribe_only=False)

        meeting_time = resolve_meeting_time(args, Path("data/recordings_20260930235900/recording.wav"))

        self.assertEqual(meeting_time.date, date(2026, 9, 30))
        self.assertEqual(meeting_time.started_at, datetime(2026, 9, 30, 23, 59, 0))
        self.assertTrue(meeting_time.certain)

    def test_meeting_time_falls_back_to_file_modified_time(self) -> None:
        """手がかりのない音声ファイルは、更新日時の日付を会議の日付として推測する。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "meeting.m4a"
            path.write_bytes(b"")
            modified_at = datetime(2026, 10, 5, 15, 0, 0).timestamp()
            os.utime(path, (modified_at, modified_at))
            args = argparse.Namespace(title=None, participants=[], tags=[], keep_transcript=False, transcribe_only=False)

            meeting_time = resolve_meeting_time(args, path)

            self.assertEqual(meeting_time.date, date(2026, 10, 5))
            self.assertFalse(meeting_time.certain)

    def test_asks_meeting_name_and_participants_when_not_given(self) -> None:
        """引数に無い会議名と参加者を尋ね、「、」区切りの参加者を分ける。"""
        args = build_record_parser().parse_args([])
        answers = iter(["週次定例", "田中 太郎、佐藤,鈴木"])

        asked = ask_missing_meeting_info(args, input_fn=lambda prompt: next(answers), interactive=True)

        self.assertEqual(asked.title, "週次定例")
        self.assertEqual(asked.participants, ["田中 太郎", "佐藤", "鈴木"])

    def test_empty_answers_leave_fields_for_inference(self) -> None:
        """Enterだけなら空のまま返し、要約時の推定に任せる。"""
        args = build_record_parser().parse_args([])

        asked = ask_missing_meeting_info(args, input_fn=lambda prompt: "", interactive=True)

        self.assertIsNone(asked.title)
        self.assertEqual(asked.participants, [])

    def test_does_not_ask_for_fields_given_as_arguments(self) -> None:
        """引数で指定した項目は尋ねない。"""
        args = build_record_parser().parse_args(["--title", "定例MTG", "--participant", "田中"])
        prompts: list[str] = []

        asked = ask_missing_meeting_info(
            args, input_fn=lambda prompt: prompts.append(prompt) or "", interactive=True
        )

        self.assertEqual(prompts, [])
        self.assertEqual((asked.title, asked.participants), ("定例MTG", ["田中"]))

    def test_does_not_ask_when_not_run_from_terminal(self) -> None:
        """端末から実行していなければ尋ねず、そのまま推定に任せる。"""
        args = build_record_parser().parse_args([])

        def fail(prompt: str) -> str:
            raise AssertionError("尋ねてはいけない")

        self.assertIs(ask_missing_meeting_info(args, input_fn=fail, interactive=False), args)

    def test_closed_input_is_treated_as_skipped(self) -> None:
        """入力が閉じていても止まらず、省略として扱う。"""
        args = build_record_parser().parse_args([])

        def closed(prompt: str) -> str:
            raise EOFError

        asked = ask_missing_meeting_info(args, input_fn=closed, interactive=True)

        self.assertEqual((asked.title, asked.participants), (None, []))

    def test_uses_inferred_name_and_participants_when_not_given(self) -> None:
        """会議名・参加者が無ければ、要約時に推定した値でノートを作る。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            transcript_path = temporary_path / "2026-12-01-x.transcript.txt"
            transcript_path.write_text("[A] 0.00s–1.00s: 田中です\n", encoding="utf-8")
            args = argparse.Namespace(
                transcript_path=transcript_path, title=None, participants=[], tags=[], keep_transcript=False, date=None
            )
            analyzer = FixedAnalyzer(title="新機能の仕様確認", participants=["田中", "佐藤"])

            note_path = run_note(args, analyzer=analyzer, notes_dir=temporary_path / "notes")

            note = note_path.read_text(encoding="utf-8")
            self.assertEqual(note_path.name, "2026-12-01-新機能の仕様確認.md")
            self.assertIn('participants: ["田中", "佐藤"]', note)

    def test_given_name_and_participants_win_over_inferred(self) -> None:
        """指定した会議名・参加者は、推定した値より優先する。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            transcript_path = temporary_path / "2026-12-01-x.transcript.txt"
            transcript_path.write_text("[A] 0.00s–1.00s: 田中です\n", encoding="utf-8")
            args = argparse.Namespace(
                transcript_path=transcript_path, title="定例MTG", participants=["鈴木"], tags=[], keep_transcript=False, date=None
            )
            analyzer = FixedAnalyzer(title="新機能の仕様確認", participants=["田中"])

            note_path = run_note(args, analyzer=analyzer, notes_dir=temporary_path / "notes")

            self.assertEqual(note_path.name, "2026-12-01-定例MTG.md")
            self.assertIn('participants: ["鈴木"]', note_path.read_text(encoding="utf-8"))

    def test_falls_back_to_date_title_when_nothing_is_inferred(self) -> None:
        """推定もできなければ、これまでどおり日時から会議名を作る。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            transcript_path = temporary_path / "data" / "recordings_20261201093000" / TRANSCRIPT_FILENAME
            transcript_path.parent.mkdir(parents=True)
            transcript_path.write_text("[A] 0.00s–1.00s: 発言\n", encoding="utf-8")
            args = argparse.Namespace(
                transcript_path=transcript_path, title=None, participants=[], tags=[], keep_transcript=False, date=None
            )

            note_path = run_note(args, analyzer=FixedAnalyzer(title=None, participants=[]), notes_dir=temporary_path / "notes")

            self.assertEqual(note_path.name, "2026-12-01-meeting-20261201-093000.md")

    def test_record_parser_accepts_transcribe_only(self) -> None:
        """録音コマンドで、文字起こしで止める指定を受け付ける。"""
        self.assertTrue(build_record_parser().parse_args(["--transcribe-only"]).transcribe_only)
        self.assertFalse(build_record_parser().parse_args([]).transcribe_only)

    def test_run_record_stops_after_transcription_when_requested(self) -> None:
        """文字起こしで止める指定では、要約を呼ばず文字起こしだけを保存する。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            notes_dir = temporary_path / "notes"
            statuses: list[str] = []
            args = argparse.Namespace(
                title="要約なし", participants=[], tags=[], keep_transcript=False, transcribe_only=True
            )

            with patch("app.cli._resolve_recording_output_dir", return_value=temporary_path / "recording"):
                exit_code = run_record(
                    args,
                    recorder=FakeMeetingRecorder(),
                    stt_provider=RecordingSttProvider(),
                    analyzer=NeverCalledAnalyzer(),
                    notes_dir=notes_dir,
                    on_status=statuses.append,
                )

            self.assertEqual(exit_code, 0)
            saved = sorted(path for path in notes_dir.rglob("*") if path.is_file())
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0].parent.parent, notes_dir / "transcripts")
            self.assertTrue(saved[0].name.endswith("-要約なし.transcript.txt"))
            self.assertEqual(saved[0].read_text(encoding="utf-8"), "[A] 0.00s–1.00s: recording\n")
            self.assertIn("python -m app note", statuses[-1])
            self.assertIn('--title "要約なし"', statuses[-1])

    def test_run_record_does_not_require_llm_settings_when_transcribe_only(self) -> None:
        """文字起こしで止めるなら、要約用のキーが無くても録音を始められる。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            args = argparse.Namespace(
                title="設定なし", participants=[], tags=[], keep_transcript=False, transcribe_only=True
            )

            with (
                patch("app.llm.anthropic.settings", replace(settings, anthropic_api_key=None)),
                patch("app.cli._resolve_recording_output_dir", return_value=temporary_path / "recording"),
            ):
                exit_code = run_record(
                    args,
                    recorder=FakeMeetingRecorder(),
                    stt_provider=RecordingSttProvider(),
                    notes_dir=temporary_path / "notes",
                )

            self.assertEqual(exit_code, 0)

    def test_run_pipeline_stops_after_transcription_when_requested(self) -> None:
        """音声ファイルからの生成でも、文字起こしで止められる。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory)
            args = argparse.Namespace(
                audio_path=Path("sample.m4a"),
                title="定例MTG",
                participants=[],
                tags=[],
                keep_transcript=False,
                transcribe_only=True,
            )

            output_path = run_pipeline(
                args, stt_provider=FakeSttProvider(), analyzer=NeverCalledAnalyzer(), notes_dir=notes_dir
            )

            self.assertTrue(output_path.name.endswith("-定例MTG.transcript.txt"))
            self.assertEqual(output_path.parent.parent, notes_dir / "transcripts")
            self.assertEqual([path.name for path in notes_dir.iterdir()], ["transcripts"])

    def test_reports_transcription_progress_as_percentage(self) -> None:
        """区間が確定するたびの位置から、全体に対する割合を表示する。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "recording.wav"
            write_float_wav(path, tone(seconds=2))
            statuses: list[str] = []

            class ProgressingSttProvider(SttProvider):
                """区間の確定を順に知らせる。"""

                def transcribe(self, audio_path: Path, *, on_progress: ProgressCallback | None = None) -> list[Segment]:
                    for seconds in (0.1, 0.5, 0.55, 1.0, 2.0):
                        on_progress(seconds)
                    return [Segment(speaker="A", start=0.0, end=2.0, text="発言")]

            _transcribe_audio(path, ProgressingSttProvider(), report_status=statuses.append)

            progress = [status for status in statuses if status.startswith("文字起こし中... ")]
            # 10%の区切りをまたいだときだけ出す。5%（最初の区切りの手前）と
            # 27%（25%と同じ区切りの中）は間引かれる。
            self.assertEqual(
                progress,
                [
                    "文字起こし中... 25% (0分00秒 / 0分02秒)",
                    "文字起こし中... 50% (0分01秒 / 0分02秒)",
                    "文字起こし中... 100% (0分02秒 / 0分02秒)",
                ],
            )


if __name__ == "__main__":
    unittest.main()
