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
    _append_transcript,
    _transcribe_audio,
    EXIT_NO_SPEECH,
    RECORDING_FILENAME,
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
from app.llm import LlmConnectionError, LlmError, MeetingAnalysis, Task
from app.settings import settings
from app.stt import ProgressCallback, Segment, SttConnectionError, SttError, SttProvider
from wav_fixtures import silence, tone, write_float_wav


def saved_files(notes_dir: Path, kind: str | None = None) -> list[Path]:
    """NOTES_DIR（または種類ごとのディレクトリ）に保存されたファイルを、名前順に返す。"""
    root = notes_dir if kind is None else notes_dir / kind
    if not root.exists():
        return []
    return sorted(path for path in root.rglob("*") if path.is_file())


def saved_file(notes_dir: Path, kind: str) -> Path:
    """種類ごとのディレクトリに1つだけ保存されたファイルを返す。"""
    files = saved_files(notes_dir, kind)
    assert len(files) == 1, files
    return files[0]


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


class DisconnectingAnalyzer(FakeAnalyzer):
    """最初の数回だけ失敗するテスト用分析器。"""

    def __init__(self, failures: int, error: LlmError | None = None) -> None:
        super().__init__()
        self.failures = failures
        self.error = error if error is not None else LlmConnectionError("Claude との通信が切れました")

    def analyze(self, transcript: str) -> MeetingAnalysis:
        """``failures`` 回までは失敗し、それ以降は成功する。"""
        analysis = super().analyze(transcript)
        if len(self.transcripts) <= self.failures:
            raise self.error
        return analysis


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
            ["--title", "定例MTG", "--participant", "田中", "--tag", "project-a"]
        )
        self.assertEqual(args.title, "定例MTG")
        self.assertEqual(args.participants, ["田中"])
        self.assertEqual(args.tags, ["project-a"])

    def test_run_record_records_into_audio_month_of_notes_dir(self) -> None:
        """録音中は NOTES_DIR/audio/YYYY-MM/ の作業用ディレクトリへ書き、data/ は使わない。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory) / "notes"
            recorder = FakeRecorder()
            args = argparse.Namespace(title=None, participants=[], tags=[], transcribe_only=False)

            with patch("app.cli.settings", replace(settings, recording_block_seconds=20)):
                # 録音前の設定検査が実行する人の .env を読まないよう、STT と要約器も差し替える。
                exit_code = run_record(
                    args, recorder=recorder, stt_provider=FakeSttProvider(), analyzer=FakeAnalyzer(), notes_dir=notes_dir
                )

            # 音声が1つも出ないまま停止した録音は、ノートを作らず作業用ディレクトリごと破棄する。
            self.assertEqual(exit_code, EXIT_NO_SPEECH)
            self.assertIsNotNone(recorder.output_dir)
            self.assertEqual(recorder.output_dir.parent.parent, notes_dir / "audio")
            self.assertRegex(recorder.output_dir.parent.name, r"^\d{4}-\d{2}$")
            self.assertRegex(recorder.output_dir.name, r"^\.recording-\d{14}$")
            self.assertEqual(recorder.block_seconds, 20)
            self.assertEqual(saved_files(notes_dir), [])
            self.assertFalse((notes_dir / "audio").exists())

    def test_run_pipeline_writes_note_and_transcript(self) -> None:
        """API層を差し替え、一気通貫でMarkdownと文字起こしを保存できる。文字起こしは指定が無くても保存する。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory)
            args = argparse.Namespace(
                audio_path=Path("sample.m4a"),
                title="定例MTG",
                participants=["田中"],
                tags=["project-a"],
               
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
            transcript_path = saved_file(notes_dir, "transcripts")
            self.assertEqual(transcript_path.parent.name, output_path.parent.name)
            self.assertEqual(transcript_path.name, output_path.name.removesuffix(".md") + ".transcript.txt")
            self.assertNotIn("確認しました。", output_path.read_text(encoding="utf-8"))
            # 音声ファイルは元の場所に残し、NOTES_DIR へはコピーしない。
            self.assertFalse((notes_dir / "audio").exists())

    def test_run_record_stops_before_recording_without_stt_key(self) -> None:
        """STTのキーが無い場合は、録音を始める前に止める。"""
        args = argparse.Namespace(title="設定テスト", participants=[], tags=[], transcribe_only=False)

        with patch("app.cli.settings", replace(settings, openai_api_key=None)):
            with self.assertRaises(SttError) as raised:
                run_record(args, recorder=NeverCalledRecorder(), analyzer=FakeAnalyzer())

        self.assertIn("OPENAI_API_KEY", str(raised.exception))

    def test_run_record_stops_before_recording_without_llm_key(self) -> None:
        """要約用のキーが無い場合も、録音を始める前に止める。"""
        args = argparse.Namespace(title="設定テスト", participants=[], tags=[], transcribe_only=False)

        with patch("app.llm.anthropic.settings", replace(settings, anthropic_api_key=None)):
            with self.assertRaises(LlmError) as raised:
                run_record(args, recorder=NeverCalledRecorder(), stt_provider=FakeSttProvider())

        self.assertIn("ANTHROPIC_API_KEY", str(raised.exception))

    def test_run_pipeline_stops_before_transcribing_without_stt_key(self) -> None:
        """音声ファイルからの生成でも、STTのキーが無ければ録音の経路と同じ案内で止める。"""
        args = argparse.Namespace(
            audio_path=Path("sample.m4a"), title=None, participants=[], tags=[], transcribe_only=False
        )

        with patch("app.cli.settings", replace(settings, openai_api_key=None)):
            with self.assertRaises(SttError) as raised:
                run_pipeline(args, analyzer=FakeAnalyzer())

        self.assertIn("OPENAI_API_KEY", str(raised.exception))

    def test_run_pipeline_stops_before_transcribing_without_llm_key(self) -> None:
        """要約用のキーが無い場合は、料金のかかる文字起こしを始める前に止める。"""
        provider = RecordingSttProvider()
        args = argparse.Namespace(
            audio_path=Path("sample.m4a"), title=None, participants=[], tags=[], transcribe_only=False
        )

        with patch("app.llm.anthropic.settings", replace(settings, anthropic_api_key=None)):
            with self.assertRaises(LlmError) as raised:
                run_pipeline(args, stt_provider=provider)

        self.assertIn("ANTHROPIC_API_KEY", str(raised.exception))
        self.assertEqual(provider.paths, [])

    def test_run_note_stops_without_llm_key(self) -> None:
        """保存済みの文字起こしからの生成でも、要約用のキーが無ければ同じ案内で止める。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            transcript_path = Path(temporary_directory) / "2026-12-01-x.transcript.txt"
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
                audio_path=path, title=None, participants=[], tags=[], transcribe_only=False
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
            notes_dir = temporary_path / "notes"
            provider = RecordingSttProvider()
            analyzer = FakeAnalyzer()
            args = argparse.Namespace(title="一括文字起こし", participants=[], tags=[], transcribe_only=False)

            exit_code = run_record(
                args,
                recorder=FakeMeetingRecorder(),
                stt_provider=provider,
                analyzer=analyzer,
                notes_dir=notes_dir,
            )

            self.assertEqual(exit_code, 0)
            audio_path = saved_file(notes_dir, "audio")
            self.assertEqual(provider.paths, [audio_path])
            self.assertEqual(analyzer.transcripts, [f"[A] 0.00s–1.00s: {audio_path.stem}"])
            note = saved_file(notes_dir, "summaries").read_text(encoding="utf-8")
            self.assertNotIn("## 文字起こし", note)

    def test_run_record_saves_summary_transcript_and_audio_under_notes(self) -> None:
        """要約・文字起こし・録音を、NOTES_DIR の種類ごと・月ごとのディレクトリへ同じ名前で保存する。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory) / "notes"
            args = argparse.Namespace(
                title="定例", participants=[], tags=[], transcribe_only=False, date=date(2026, 10, 7)
            )

            exit_code = run_record(
                args,
                recorder=FakeMeetingRecorder(),
                stt_provider=RecordingSttProvider(),
                analyzer=FakeAnalyzer(),
                notes_dir=notes_dir,
            )

            self.assertEqual(exit_code, 0)
            self.assertEqual(
                saved_files(notes_dir),
                [
                    notes_dir / "audio" / "2026-10" / "2026-10-07-定例.wav",
                    notes_dir / "summaries" / "2026-10" / "2026-10-07-定例.md",
                    notes_dir / "transcripts" / "2026-10" / "2026-10-07-定例.transcript.txt",
                ],
            )

    def test_run_record_renames_all_files_to_inferred_title(self) -> None:
        """会議名を内容から推定したときは、文字起こしと録音も要約と同じ名前へ移す。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory) / "notes"
            statuses: list[str] = []
            args = argparse.Namespace(
                title=None, participants=[], tags=[], transcribe_only=False, date=date(2026, 10, 7)
            )

            exit_code = run_record(
                args,
                recorder=FakeMeetingRecorder(),
                stt_provider=FakeSttProvider(),
                analyzer=FixedAnalyzer(title="採用面談", participants=[]),
                notes_dir=notes_dir,
                on_status=statuses.append,
            )

            self.assertEqual(exit_code, 0)
            self.assertEqual(
                [path.name for path in saved_files(notes_dir)],
                ["2026-10-07-採用面談.wav", "2026-10-07-採用面談.md", "2026-10-07-採用面談.transcript.txt"],
            )
            self.assertTrue(any("会議名に合わせて移しました" in status for status in statuses))

    def test_run_record_adds_serial_when_same_name_exists(self) -> None:
        """同じ日に同じ会議名で録ったときは、3つとも同じ連番を付けて前の会議を上書きしない。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory) / "notes"
            args = argparse.Namespace(
                title="定例", participants=[], tags=[], transcribe_only=False, date=date(2026, 10, 7)
            )

            for _ in range(2):
                run_record(
                    args,
                    recorder=FakeMeetingRecorder(),
                    stt_provider=RecordingSttProvider(),
                    analyzer=FakeAnalyzer(),
                    notes_dir=notes_dir,
                )

            for kind, extension in (("audio", ".wav"), ("summaries", ".md"), ("transcripts", ".transcript.txt")):
                self.assertEqual(
                    [path.name for path in saved_files(notes_dir, kind)],
                    [f"2026-10-07-定例-2{extension}", f"2026-10-07-定例{extension}"],
                )

    def test_run_record_keeps_transcript_before_summarizing(self) -> None:
        """要約が失敗しても作り直せるよう、文字起こしを要約より先に NOTES_DIR/transcripts/ へ保存する。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory) / "notes"
            args = argparse.Namespace(title="保存テスト", participants=[], tags=[], transcribe_only=False)

            class FailingAnalyzer:
                def analyze(self, transcript: str) -> MeetingAnalysis:
                    raise LlmError("要約に失敗しました")

            with self.assertRaises(LlmError):
                run_record(
                    args,
                    recorder=FakeMeetingRecorder(),
                    stt_provider=FakeSttProvider(),
                    analyzer=FailingAnalyzer(),
                    notes_dir=notes_dir,
                )

            self.assertEqual(saved_files(notes_dir, "summaries"), [])
            self.assertTrue(saved_file(notes_dir, "audio").is_file())
            transcript = saved_file(notes_dir, "transcripts").read_text(encoding="utf-8")
            self.assertIn("確認しました。", transcript)

    def test_run_record_offsets_timestamps_of_later_parts(self) -> None:
        """分割して文字起こしした場合も、時刻は録音全体の位置に揃える。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            notes_dir = temporary_path / "notes"
            args = argparse.Namespace(title="分割テスト", participants=[], tags=[], transcribe_only=False)

            def split(path: Path, **_keywords: object) -> list[AudioPart]:
                return [AudioPart(path=path, start_seconds=0.0), AudioPart(path=path, start_seconds=600.0)]

            with patch("app.cli.split_for_transcription", side_effect=split):
                run_record(
                    args,
                    recorder=FakeMeetingRecorder(),
                    stt_provider=RecordingSttProvider(),
                    analyzer=FakeAnalyzer(),
                    notes_dir=notes_dir,
                )

            stem = saved_file(notes_dir, "audio").stem
            transcript = saved_file(notes_dir, "transcripts").read_text(encoding="utf-8")
            self.assertEqual(
                transcript.splitlines(),
                [f"[A] 0.00s–1.00s: {stem}", f"[A] 600.00s–601.00s: {stem}"],
            )

    def test_run_record_keeps_transcript_of_finished_parts_on_failure(self) -> None:
        """分割の途中で失敗しても、成功した断片の文字起こしは残して案内する。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            notes_dir = temporary_path / "notes"
            statuses: list[str] = []
            args = argparse.Namespace(title="途中失敗テスト", participants=[], tags=[], transcribe_only=False)

            def split(path: Path, **_keywords: object) -> list[AudioPart]:
                return [AudioPart(path=path, start_seconds=0.0), AudioPart(path=path, start_seconds=600.0)]

            with patch("app.cli.split_for_transcription", side_effect=split):
                exit_code = run_record(
                    args,
                    recorder=FakeMeetingRecorder(),
                    stt_provider=SecondPartFailingSttProvider(),
                    analyzer=FakeAnalyzer(),
                    notes_dir=notes_dir,
                    on_status=statuses.append,
                )

            self.assertEqual(exit_code, EXIT_FAILED)
            transcript_path = saved_file(notes_dir, "transcripts")
            audio_path = saved_file(notes_dir, "audio")
            self.assertEqual(transcript_path.read_text(encoding="utf-8").splitlines(), ["[A] 0.00s–1.00s: 前半"])
            self.assertIn("クレジット残高が不足しています", statuses[-1])
            self.assertIn(f"python -m app note {transcript_path}", statuses[-1])
            self.assertIn(f"python -m app.cli {audio_path}", statuses[-1])

    def test_run_pipeline_keeps_transcript_of_finished_parts_on_failure(self) -> None:
        """音声ファイルからの生成でも、途中で失敗したら、成功した断片の文字起こしを残して案内する。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory) / "notes"
            args = argparse.Namespace(
                audio_path=Path("sample.m4a"), title="途中失敗テスト", participants=[], tags=[], transcribe_only=False
            )

            def split(path: Path, **_keywords: object) -> list[AudioPart]:
                return [AudioPart(path=path, start_seconds=0.0), AudioPart(path=path, start_seconds=600.0)]

            with (
                patch("app.cli.split_for_transcription", side_effect=split),
                patch("builtins.print") as printed,
                self.assertRaisesRegex(SttError, "クレジット残高"),
            ):
                run_pipeline(
                    args,
                    stt_provider=SecondPartFailingSttProvider(),
                    analyzer=NeverCalledAnalyzer(),
                    notes_dir=notes_dir,
                )

            transcript_path = saved_file(notes_dir, "transcripts")
            self.assertEqual(transcript_path.read_text(encoding="utf-8").splitlines(), ["[A] 0.00s–1.00s: 前半"])
            self.assertIn(f"python -m app note {transcript_path}", printed.call_args_list[-1].args[0])

    def test_rewrites_the_transcript_when_a_part_could_not_be_appended(self) -> None:
        """断片の書き足しに一度失敗しても、最後に全文を書き直し、抜けたまま「保存しました」と言わない。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory) / "notes"
            args = argparse.Namespace(title="書き足し失敗", participants=[], tags=[], transcribe_only=True)

            def split(path: Path, **_keywords: object) -> list[AudioPart]:
                return [AudioPart(path=path, start_seconds=0.0), AudioPart(path=path, start_seconds=600.0)]

            written: list[Path] = []

            def append_only_the_first_part(path: Path, segments: list[Segment]) -> None:
                if not written:
                    _append_transcript(path, segments)
                written.append(path)

            with (
                patch("app.cli.split_for_transcription", side_effect=split),
                patch("app.cli._append_transcript", side_effect=append_only_the_first_part),
            ):
                exit_code = run_record(
                    args, recorder=FakeMeetingRecorder(), stt_provider=FakeSttProvider(), notes_dir=notes_dir
                )

            self.assertEqual(exit_code, 0)
            lines = saved_file(notes_dir, "transcripts").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 4)
            self.assertEqual(lines[2], "[A] 600.00s–601.25s: 次回までに資料を作成します。")

    def test_reports_a_transcript_that_could_not_be_saved(self) -> None:
        """文字起こしを1行も保存できなければ、成功と言わず、理由と、残した録音からのやり直し方を伝える。"""

        class BlockingSttProvider(FakeSttProvider):
            """文字起こしの間に、文字起こしの保存先へ書けなくなる状態を作る。"""

            def transcribe(self, path: Path, *, on_progress: ProgressCallback | None = None) -> list[Segment]:
                (month,) = (notes_dir / "transcripts").iterdir()
                month.rmdir()
                month.write_text("", encoding="utf-8")
                return super().transcribe(path)

        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory) / "notes"
            statuses: list[str] = []
            args = argparse.Namespace(title="保存失敗", participants=[], tags=[], transcribe_only=True)

            exit_code = run_record(
                args,
                recorder=FakeMeetingRecorder(),
                stt_provider=BlockingSttProvider(),
                notes_dir=notes_dir,
                on_status=statuses.append,
            )

            self.assertEqual(exit_code, EXIT_FAILED)
            self.assertIn("文字起こしを保存できませんでした", statuses[-1])
            self.assertIn(f"python -m app.cli {saved_file(notes_dir, 'audio')}", statuses[-1])
            self.assertFalse([status for status in statuses if status.startswith("文字起こしを保存しました")])

    def test_does_not_leave_an_empty_transcript_when_the_disk_is_full(self) -> None:
        """空き容量が無くて1行も書けなかったとき、空のファイルを途中までの文字起こしとして残さない。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "2026-09-12-定例.transcript.txt"
            path.touch()
            segments = [Segment(speaker="A", start=0.0, end=1.0, text="発言")]

            with patch.object(Path, "open", side_effect=OSError(28, "No space left on device")):
                _append_transcript(path, segments)

            self.assertFalse(path.exists())

    def test_run_pipeline_leaves_nothing_when_no_part_is_transcribed(self) -> None:
        """1本も文字起こしできなかったとき、発話が無かったときは、空のディレクトリも残さない。"""
        for provider, error in ((FailingSttProvider(), SttError), (SilentSttProvider(), NoSpeechError)):
            with self.subTest(provider=type(provider).__name__), tempfile.TemporaryDirectory() as temporary_directory:
                notes_dir = Path(temporary_directory) / "notes"
                notes_dir.mkdir()
                args = argparse.Namespace(
                    audio_path=Path("sample.m4a"), title="失敗テスト", participants=[], tags=[], transcribe_only=False
                )

                with self.assertRaises(error):
                    run_pipeline(args, stt_provider=provider, analyzer=NeverCalledAnalyzer(), notes_dir=notes_dir)

                self.assertEqual(list(notes_dir.iterdir()), [])

    def test_run_record_writes_note_when_recording_is_interrupted(self) -> None:
        """録音が途中で切れても、取得できた音声から会議ノートを作る。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            notes_dir = temporary_path / "notes"
            statuses: list[str] = []
            args = argparse.Namespace(title="中断テスト", participants=[], tags=[], transcribe_only=False)

            exit_code = run_record(
                args,
                recorder=InterruptedRecorder(),
                stt_provider=RecordingSttProvider(),
                analyzer=FakeAnalyzer(),
                notes_dir=notes_dir,
                on_status=statuses.append,
            )

            self.assertEqual(exit_code, 0)
            self.assertTrue(saved_file(notes_dir, "summaries").is_file())
            # 理由は録音ヘルパーが表示済みなので、画面には続きだけを出す。
            self.assertIn("録音は途中で終了しましたが、取得できた0分00秒ぶんから会議ノートを作成します。", statuses)

    def test_run_record_tells_where_the_recording_is_when_stopping_is_interrupted(self) -> None:
        """停止を待つ間にもう一度止められたら、録音を残し、その場所と会議ノートを作る手立てを伝える。

        録音は、会議の名前へ移す前の隠しディレクトリにあり、知らせないと見つけられない。
        """

        class TwiceInterruptedRecorder(FakeMeetingRecorder):
            def record(self, output_dir: Path, block_seconds: int) -> int:
                super().record(output_dir, block_seconds)
                raise KeyboardInterrupt

        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory) / "notes"
            statuses: list[str] = []
            args = argparse.Namespace(title="中断テスト", participants=[], tags=[], transcribe_only=False)

            with self.assertRaises(KeyboardInterrupt):
                run_record(
                    args,
                    recorder=TwiceInterruptedRecorder(),
                    stt_provider=FakeSttProvider(),
                    analyzer=NeverCalledAnalyzer(),
                    notes_dir=notes_dir,
                    on_status=statuses.append,
                )

            self.assertIn(f"python -m app.cli {saved_file(notes_dir, 'audio')}", statuses[-1])

    def test_run_record_tells_where_the_recording_is_when_it_cannot_be_moved(self) -> None:
        """停止後に保存先を用意できなくても、録音は消さず、隠しディレクトリの中の場所とやり直し方を伝える。"""

        class BlockingRecorder(FakeMeetingRecorder):
            """録音の間に、文字起こしの保存先を作れなくなる状態を作る。"""

            def record(self, output_dir: Path, block_seconds: int) -> int:
                (notes_dir / "transcripts").write_text("", encoding="utf-8")
                return super().record(output_dir, block_seconds)

        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory) / "notes"
            notes_dir.mkdir()
            events_path = Path(temporary_directory) / "events.jsonl"
            statuses: list[str] = []
            args = argparse.Namespace(title="保存失敗", participants=[], tags=[], transcribe_only=False)

            with patch.dict(os.environ, {"LMN_EVENTS_PATH": str(events_path)}):
                exit_code = run_record(
                    args,
                    recorder=BlockingRecorder(),
                    stt_provider=FailingSttProvider(),
                    analyzer=NeverCalledAnalyzer(),
                    notes_dir=notes_dir,
                    on_status=statuses.append,
                )

            self.assertEqual(exit_code, EXIT_FAILED)
            recording_path = saved_file(notes_dir, "audio")
            self.assertEqual(recording_path.name, RECORDING_FILENAME)
            self.assertIn("録音を保存先へ移せませんでした", statuses[-1])
            self.assertIn(f"python -m app.cli {recording_path}", statuses[-1])
            # アプリは、このイベントの場所を使って「録音からやり直す」を出す。
            events = events_path.read_text(encoding="utf-8")
            self.assertIn(str(recording_path), events)

    def test_run_record_reports_recorder_failure_reason(self) -> None:
        """録音ヘルパーが失敗した場合は、終了コードではなく理由を伝える。"""
        exit_code, statuses, _ = self._run_record(FailingRecorder(), FakeSttProvider())

        self.assertEqual(exit_code, EXIT_FAILED)
        self.assertEqual(statuses[-1], "録音に失敗しました: 録音を開始できませんでした: 画面収録の許可がありません")

    def test_run_record_discards_silent_recording(self) -> None:
        """発話が無い録音はSTTへ送らず、録音データごと破棄する。"""
        provider = RecordingSttProvider()
        exit_code, statuses, notes_dir = self._run_record(SilentRecorder(), provider)

        self.assertEqual(exit_code, EXIT_NO_SPEECH)
        self.assertEqual(provider.paths, [])
        self.assertEqual(statuses[-1], "発話を検出できませんでした。会議ノートは作成せず、録音データは破棄しました。")
        self.assertEqual(saved_files(notes_dir), [])
        self.assertEqual(list(notes_dir.iterdir()) if notes_dir.exists() else [], [])

    def test_run_record_keeps_recording_when_transcript_is_empty(self) -> None:
        """音のある録音で文字起こし結果だけが空なら、会議ノートは作らず録音を残す。

        STT の取りこぼしでも空になりうるため、録り直せない録音を消さない。
        """
        exit_code, statuses, notes_dir = self._run_record(FakeMeetingRecorder(), SilentSttProvider())

        self.assertEqual(exit_code, EXIT_NO_SPEECH)
        audio = saved_file(notes_dir, "audio")
        self.assertTrue(audio.is_file())
        self.assertEqual(saved_files(notes_dir, "transcripts"), [])
        self.assertEqual(saved_files(notes_dir, "summaries"), [])
        self.assertIn("録音は残してあります", statuses[-1])
        self.assertIn(str(audio), statuses[-1])

    @patch("app.cli.RETRY_DELAYS_SECONDS", (0, 0))
    def test_resends_after_connection_is_lost(self) -> None:
        """スリープなどで通信が切れても、送り直して文字起こしを完了させる。"""
        provider = DisconnectingSttProvider(failures=2)

        exit_code, statuses, notes_dir = self._run_record(FakeMeetingRecorder(), provider)

        self.assertEqual(exit_code, 0)
        self.assertEqual(provider.calls, 3)
        self.assertTrue(any("後に送り直します" in status for status in statuses))
        self.assertTrue(saved_file(notes_dir, "summaries").is_file())
        self.assertIn("再開後の発言", saved_file(notes_dir, "transcripts").read_text(encoding="utf-8"))

    @patch("app.cli.RETRY_DELAYS_SECONDS", (0, 0))
    def test_gives_up_when_connection_does_not_come_back(self) -> None:
        """送り直しても通信が戻らなければ、録音を残して失敗にする。"""
        provider = DisconnectingSttProvider(failures=10)

        exit_code, statuses, notes_dir = self._run_record(FakeMeetingRecorder(), provider)

        self.assertEqual(exit_code, EXIT_FAILED)
        self.assertEqual(provider.calls, 3)
        self.assertIn("2回送り直しましたが", statuses[-1])
        self.assertTrue(saved_file(notes_dir, "audio").is_file())

    @patch("app.cli.RETRY_DELAYS_SECONDS", (0, 0))
    def test_does_not_resend_failures_that_waiting_cannot_fix(self) -> None:
        """残高不足などは待っても直らないため、送り直さずにすぐ止める。"""
        provider = DisconnectingSttProvider(failures=10, error=SttError("クレジット残高が不足しています"))

        exit_code, _statuses, _notes_dir = self._run_record(FakeMeetingRecorder(), provider)

        self.assertEqual(exit_code, EXIT_FAILED)
        self.assertEqual(provider.calls, 1)

    @patch("app.cli.RETRY_DELAYS_SECONDS", (0, 0))
    def test_resends_the_summary_after_connection_is_lost(self) -> None:
        """要約の間に通信が切れても、送り直して会議ノートを完成させる。"""
        analyzer = DisconnectingAnalyzer(failures=2)

        exit_code, statuses, notes_dir = self._run_record(FakeMeetingRecorder(), FakeSttProvider(), analyzer)

        self.assertEqual(exit_code, 0)
        self.assertEqual(len(analyzer.transcripts), 3)
        self.assertTrue(any("Claude との通信が切れました" in status and "後に送り直します" in status for status in statuses))
        self.assertTrue(saved_file(notes_dir, "summaries").is_file())

    @patch("app.cli.RETRY_DELAYS_SECONDS", (0, 0))
    def test_gives_up_the_summary_when_waiting_does_not_help(self) -> None:
        """通信が戻らなければ決めた回数で止め、待っても直らない失敗は送り直さない。"""
        for error, calls, message in (
            (LlmConnectionError("Claude との通信が切れました"), 3, "2回送り直しましたが"),
            (LlmError("Anthropicのクレジット残高が不足しています"), 1, "残高が不足"),
        ):
            with self.subTest(message=message):
                analyzer = DisconnectingAnalyzer(failures=10, error=error)
                with self.assertRaisesRegex(LlmError, message):
                    self._run_record(FakeMeetingRecorder(), FakeSttProvider(), analyzer)
                self.assertEqual(len(analyzer.transcripts), calls)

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
        exit_code, statuses, notes_dir = self._run_record(FakeMeetingRecorder(), FailingSttProvider())

        self.assertEqual(exit_code, EXIT_FAILED)
        self.assertIn("文字起こしに失敗しました", statuses[-1])
        audio_path = saved_file(notes_dir, "audio")
        self.assertIn(str(audio_path), statuses[-1])
        self.assertEqual(saved_files(notes_dir, "summaries"), [])
        self.assertEqual(saved_files(notes_dir), [audio_path])

    def _run_record(
        self, recorder: AudioRecorder, provider: SttProvider, analyzer: FakeAnalyzer | None = None
    ) -> tuple[int, list[str], Path]:
        """ノートの保存先を一時領域に向けて録音処理を実行する。"""
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        notes_dir = Path(temporary_directory.name) / "notes"
        statuses: list[str] = []
        args = argparse.Namespace(title="テスト", participants=[], tags=[], transcribe_only=False)

        exit_code = run_record(
            args,
            recorder=recorder,
            stt_provider=provider,
            analyzer=analyzer if analyzer is not None else FakeAnalyzer(),
            notes_dir=notes_dir,
            on_status=statuses.append,
        )

        return exit_code, statuses, notes_dir

    def test_run_note_rebuilds_note_from_saved_transcript(self) -> None:
        """保存済みの文字起こしから会議ノートを作り直せる。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            transcript_path = temporary_path / "transcript.txt"
            transcript_path.write_text("[A] 0.00s–1.00s: 復旧テストです\n", encoding="utf-8")
            args = build_note_parser().parse_args([str(transcript_path), "--title", "復旧した会議"])

            analyzer = FakeAnalyzer()
            note_path = run_note(args, analyzer=analyzer, notes_dir=temporary_path / "notes")

            self.assertIn("復旧した会議", note_path.read_text(encoding="utf-8"))
            self.assertEqual(analyzer.transcripts, ["[A] 0.00s–1.00s: 復旧テストです"])

    def test_run_note_saves_summary_next_to_saved_transcript(self) -> None:
        """NOTES_DIR の文字起こしから作ると、要約を同じ月・同じ名前で保存する。今日の日付は使わない。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory) / "notes"
            transcript_path = notes_dir / "transcripts" / "2026-09" / "2026-09-12-9月の定例.transcript.txt"
            transcript_path.parent.mkdir(parents=True)
            transcript_path.write_text("[A] 0.00s–1.00s: 9月の会議\n", encoding="utf-8")
            args = build_note_parser().parse_args([str(transcript_path), "--title", "9月の定例"])

            note_path = run_note(args, analyzer=FakeAnalyzer(), notes_dir=notes_dir)

            self.assertEqual(note_path, notes_dir / "summaries" / "2026-09" / "2026-09-12-9月の定例.md")
            self.assertIn("date: 2026-09-12", note_path.read_text(encoding="utf-8"))
            self.assertTrue(transcript_path.is_file())

    def test_run_note_renames_transcript_and_audio_to_inferred_title(self) -> None:
        """文字起こしで止めた会議に、あとから会議名が決まったら、文字起こしと録音も同じ名前へ移す。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory) / "notes"
            stem = "2026-09-12-meeting-20260912-103000"
            transcript_path = notes_dir / "transcripts" / "2026-09" / f"{stem}.transcript.txt"
            audio_path = notes_dir / "audio" / "2026-09" / f"{stem}.wav"
            transcript_path.parent.mkdir(parents=True)
            audio_path.parent.mkdir(parents=True)
            transcript_path.write_text("[A] 0.00s–1.00s: 予算の話\n", encoding="utf-8")
            audio_path.write_bytes(b"RIFF")
            args = argparse.Namespace(
                transcript_path=transcript_path, title=None, participants=[], tags=[], date=None
            )

            note_path = run_note(args, analyzer=FixedAnalyzer(title="予算会議", participants=[]), notes_dir=notes_dir)

            self.assertEqual(
                saved_files(notes_dir),
                [
                    notes_dir / "audio" / "2026-09" / "2026-09-12-予算会議.wav",
                    notes_dir / "summaries" / "2026-09" / "2026-09-12-予算会議.md",
                    notes_dir / "transcripts" / "2026-09" / "2026-09-12-予算会議.transcript.txt",
                ],
            )
            self.assertEqual(note_path, notes_dir / "summaries" / "2026-09" / "2026-09-12-予算会議.md")

    def _redo(self, notes_dir: Path, saved: Path, inferred: str | None, *options: str) -> list[str]:
        """保存済みのファイルを1つ置き、それを渡したCLIを実行して、残ったファイルを返す。"""
        saved.parent.mkdir(parents=True)
        if saved.suffix == ".wav":
            write_float_wav(saved, tone())
        else:
            saved.write_text("[A] 0.00s–1.00s: 発言\n", encoding="utf-8")
        configured = replace(settings, notes_dir=notes_dir, openai_api_key="sk", anthropic_api_key="sk", claude_model="m")
        command = [str(saved)] if saved.suffix == ".wav" else ["note", str(saved)]
        with (
            patch("app.cli.settings", configured),
            patch("app.cli.OpenAiSttProvider", FakeSttProvider),
            patch("app.cli.create_default_analyzer", lambda: FixedAnalyzer(title=inferred, participants=[])),
            patch("sys.stdin.isatty", return_value=False),
        ):
            self.assertEqual(main([*command, *options]), 0)
        return [str(path.relative_to(notes_dir)) for path in saved_files(notes_dir)]

    def test_redo_keeps_the_saved_meeting_name(self) -> None:
        """会議名を付けて保存したものから作り直すと、--title が無くてもその会議名のままにする。"""
        for inferred in ("進捗の共有", None):
            with self.subTest(inferred=inferred), tempfile.TemporaryDirectory() as temporary_directory:
                notes_dir = Path(temporary_directory).resolve()
                transcript = notes_dir / "transcripts" / "2026-09" / "2026-09-12-定例MTG.transcript.txt"
                self.assertEqual(
                    self._redo(notes_dir, transcript, inferred),
                    ["summaries/2026-09/2026-09-12-定例MTG.md", "transcripts/2026-09/2026-09-12-定例MTG.transcript.txt"],
                )
            with self.subTest(inferred=inferred, kind="audio"), tempfile.TemporaryDirectory() as temporary_directory:
                notes_dir = Path(temporary_directory).resolve()
                audio = notes_dir / "audio" / "2026-09" / "2026-09-12-定例MTG.wav"
                self.assertEqual(
                    self._redo(notes_dir, audio, inferred),
                    [
                        "audio/2026-09/2026-09-12-定例MTG.wav",
                        "summaries/2026-09/2026-09-12-定例MTG.md",
                        "transcripts/2026-09/2026-09-12-定例MTG.transcript.txt",
                    ],
                )

    def test_redo_uses_the_given_or_inferred_name_when_it_should(self) -> None:
        """--title の指定は保存済みの会議名より優先する。日時だけの仮の名前は、推定した会議名に替える。"""
        for stem, options, expected in (
            ("2026-09-12-定例MTG", ("--title", "新しい名前"), "2026-09-12-新しい名前"),
            ("2026-09-12-meeting-20260912-103000", (), "2026-09-12-進捗の共有"),
            ("2026-09-12-meeting-20260912", (), "2026-09-12-進捗の共有"),
        ):
            with self.subTest(stem=stem), tempfile.TemporaryDirectory() as temporary_directory:
                notes_dir = Path(temporary_directory).resolve()
                transcript = notes_dir / "transcripts" / "2026-09" / f"{stem}.transcript.txt"
                self.assertEqual(
                    self._redo(notes_dir, transcript, "進捗の共有", *options),
                    [f"summaries/2026-09/{expected}.md", f"transcripts/2026-09/{expected}.transcript.txt"],
                )

    def test_run_note_does_not_overwrite_previous_note(self) -> None:
        """同じ文字起こしから作り直しても、前の会議ノートは上書きせず連番を付ける。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory) / "notes"
            transcript_path = notes_dir / "transcripts" / "2026-09" / "2026-09-12-定例.transcript.txt"
            transcript_path.parent.mkdir(parents=True)
            transcript_path.write_text("[A] 0.00s–1.00s: 発言\n", encoding="utf-8")
            args = build_note_parser().parse_args([str(transcript_path), "--title", "定例"])

            first = run_note(args, analyzer=FakeAnalyzer(), notes_dir=notes_dir)
            second = run_note(args, analyzer=FakeAnalyzer(), notes_dir=notes_dir)

            self.assertEqual(first.name, "2026-09-12-定例.md")
            self.assertEqual(second.name, "2026-09-12-定例-2.md")
            self.assertTrue(transcript_path.is_file())

    def test_run_note_reads_date_from_transcript_file_name(self) -> None:
        """NOTES_DIR の外にある文字起こしでも、日付で始まるファイル名なら、その日付を会議の日付にする。"""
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
        args = build_note_parser().parse_args(
            ["notes/transcripts/2026-09/2026-09-12-定例.transcript.txt", "--date", "2026-09-11"]
        )

        meeting_time = resolve_meeting_time(args, args.transcript_path)

        self.assertEqual(meeting_time.date, date(2026, 9, 11))
        self.assertTrue(meeting_time.certain)

    def test_date_option_rejects_invalid_value(self) -> None:
        """``--date`` に日付でない値を渡したら、引数の誤りとして止める。"""
        with patch("sys.stderr"), self.assertRaises(SystemExit):
            build_note_parser().parse_args(["transcript.txt", "--date", "9月12日"])

    def test_meeting_time_reads_date_from_saved_audio_name(self) -> None:
        """NOTES_DIR/audio に保存した録音は、ファイル名の日付を会議の日付にする。"""
        args = argparse.Namespace(title=None, participants=[], tags=[], transcribe_only=False)

        meeting_time = resolve_meeting_time(args, Path("notes/audio/2026-09/2026-09-30-定例.wav"))

        self.assertEqual(meeting_time.date, date(2026, 9, 30))
        self.assertTrue(meeting_time.certain)

    def test_meeting_time_falls_back_to_file_modified_time(self) -> None:
        """手がかりのない音声ファイルは、更新日時の日付を会議の日付として推測する。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            path = Path(temporary_directory) / "meeting.m4a"
            path.write_bytes(b"")
            modified_at = datetime(2026, 10, 5, 15, 0, 0).timestamp()
            os.utime(path, (modified_at, modified_at))
            args = argparse.Namespace(title=None, participants=[], tags=[], transcribe_only=False)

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
                transcript_path=transcript_path, title=None, participants=[], tags=[], date=None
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
                transcript_path=transcript_path, title="定例MTG", participants=["鈴木"], tags=[], date=None
            )
            analyzer = FixedAnalyzer(title="新機能の仕様確認", participants=["田中"])

            note_path = run_note(args, analyzer=analyzer, notes_dir=temporary_path / "notes")

            self.assertEqual(note_path.name, "2026-12-01-定例MTG.md")
            self.assertIn('participants: ["鈴木"]', note_path.read_text(encoding="utf-8"))

    def test_falls_back_to_date_title_when_nothing_is_inferred(self) -> None:
        """推定もできなければ、これまでどおり日時から会議名を作る。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            transcript_path = temporary_path / "2026-12-01-x.transcript.txt"
            transcript_path.write_text("[A] 0.00s–1.00s: 発言\n", encoding="utf-8")
            args = argparse.Namespace(
                transcript_path=transcript_path, title=None, participants=[], tags=[], date=None
            )

            note_path = run_note(args, analyzer=FixedAnalyzer(title=None, participants=[]), notes_dir=temporary_path / "notes")

            self.assertEqual(note_path.name, "2026-12-01-meeting-20261201.md")

    def test_record_falls_back_to_start_time_title_when_nothing_is_inferred(self) -> None:
        """録音から作るときは、推定できなければ録音を始めた日時から会議名を作る。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory) / "notes"
            args = argparse.Namespace(title=None, participants=[], tags=[], transcribe_only=False)

            run_record(
                args,
                recorder=FakeMeetingRecorder(),
                stt_provider=FakeSttProvider(),
                analyzer=FixedAnalyzer(title=None, participants=[]),
                notes_dir=notes_dir,
            )

            names = [path.name for path in saved_files(notes_dir)]
            self.assertEqual(len(names), 3)
            self.assertRegex(names[0], r"^\d{4}-\d{2}-\d{2}-meeting-\d{8}-\d{6}\.wav$")
            self.assertEqual({name.split(".")[0] for name in names}, {names[0].split(".")[0]})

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
                title="要約なし", participants=[], tags=[], transcribe_only=True
            )

            exit_code = run_record(
                args,
                recorder=FakeMeetingRecorder(),
                stt_provider=RecordingSttProvider(),
                analyzer=NeverCalledAnalyzer(),
                notes_dir=notes_dir,
                on_status=statuses.append,
            )

            self.assertEqual(exit_code, 0)
            self.assertEqual(saved_files(notes_dir, "summaries"), [])
            self.assertFalse((notes_dir / "summaries").exists())
            audio_path = saved_file(notes_dir, "audio")
            transcript_path = saved_file(notes_dir, "transcripts")
            self.assertTrue(audio_path.name.endswith("-要約なし.wav"))
            self.assertTrue(transcript_path.name.endswith("-要約なし.transcript.txt"))
            self.assertEqual(transcript_path.read_text(encoding="utf-8"), f"[A] 0.00s–1.00s: {audio_path.stem}\n")
            self.assertIn(f"python -m app note {transcript_path}", statuses[-1])

    def test_run_record_does_not_require_llm_settings_when_transcribe_only(self) -> None:
        """文字起こしで止めるなら、要約用のキーが無くても録音を始められる。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            args = argparse.Namespace(
                title="設定なし", participants=[], tags=[], transcribe_only=True
            )

            with patch("app.llm.anthropic.settings", replace(settings, anthropic_api_key=None)):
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
