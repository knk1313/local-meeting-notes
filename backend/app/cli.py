"""音声ファイルから会議ノートを生成するコマンドラインインターフェース。"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from threading import Event, Lock
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from typing import Callable, NoReturn, Sequence

from app.audio import AudioCaptureError, AudioRecorder, MacOsAudioRecorder
from app.audio.compress import audio_duration_seconds, compress_for_transcription
from app.audio.level import is_silent
from app.audio.wav import WavInfo, read_info
from app.audio.split import split_for_transcription
from app.events import emit
from app.llm import LlmConnectionError, LlmError, MeetingAnalysis, MeetingAnalyzer, create_default_analyzer
from app.output import (
    AUDIO_DIRNAME,
    KINDS,
    SUMMARIES_DIRNAME,
    TRANSCRIPTS_DIRNAME,
    MeetingFiles,
    MeetingMetadata,
    align_meeting_files,
    files_for_transcript,
    month_directory,
    reserve_meeting_files,
    saved_title,
    write_meeting_note,
    write_transcript,
)
from app.power import prevent_idle_sleep
from app.settings import settings
from app.stt import ProgressCallback, Segment, SttConnectionError, SttError, SttProvider
from app.stt.openai import MAX_FILE_SIZE_BYTES, OpenAiSttProvider


#: 分割した断片を同時に文字起こしする数。待ち時間の大半はAPIの応答なので並行させる。
TRANSCRIPTION_WORKERS = 3

#: 文字起こしの進み具合を表示する間隔（秒）。10%進むごとにも表示する。
PROGRESS_INTERVAL_SECONDS = 30

#: 通信が切れたとき、文字起こしの断片や要約を送り直すまでの待ち時間（秒）。合計で約14分待つ。
#: PCを閉じてスリープすると通信が切れる。開いたあとネットワークが戻るまで待てるよう、間隔を延ばしていく。
RETRY_DELAYS_SECONDS = (5, 15, 30, 60, 120, 300, 300)

#: 録音ヘルパーが書き出す、会議全体の音声ファイル名。録音後に ``NOTES_DIR/audio/YYYY-MM/`` へ移す。
RECORDING_FILENAME = "recording.wav"

#: ``YYYY-MM-DD-会議名`` のように日付で始まるファイル名。NOTES_DIR に保存した文字起こしと録音がこの形になる。
DATED_FILENAME_PATTERN = re.compile(r"^(\d{4}-\d{2}-\d{2})")

#: 参加者の入力を区切る文字。名前の中の空白（「田中 太郎」）は区切らない。
PARTICIPANT_SEPARATORS = re.compile(r"[,、，]")

#: 録音が正常に終わり、会議ノートを保存した。
EXIT_SUCCESS = 0
#: 録音または文字起こしに失敗した。録音データは調査のため残す。
EXIT_FAILED = 1
#: 発話を検出できず、会議ノートを生成しなかった。無音の録音は破棄し、文字起こしだけが空の録音は残す。
EXIT_NO_SPEECH = 2
#: 停止操作（SIGINT）で中断した。
EXIT_INTERRUPTED = 130


class NoSpeechError(SttError):
    """音声ファイルに発話が無く、会議ノートを作らなかったことを表す例外。

    ファイル入力の経路で使う。録音の経路は終了コード ``EXIT_NO_SPEECH`` で同じ状態を表す。
    """


def build_parser() -> argparse.ArgumentParser:
    """コマンドライン引数パーサーを作成する。"""
    parser = argparse.ArgumentParser(
        description="音声ファイルを文字起こし・要約し、会議ノートをMarkdownで保存します。"
    )
    parser.add_argument("audio_path", type=Path, metavar="AUDIO_PATH", help="音声ファイルのパス")
    _add_metadata_arguments(parser)
    _add_transcribe_only_argument(parser)
    return parser


def build_note_parser() -> argparse.ArgumentParser:
    """保存済み文字起こしから会議ノートを作るコマンドの引数パーサーを作成する。"""
    parser = argparse.ArgumentParser(
        description="保存した文字起こし(NOTES_DIR/transcripts/YYYY-MM/*.transcript.txt)から会議ノートを生成します。"
    )
    parser.add_argument(
        "transcript_path", type=Path, metavar="TRANSCRIPT_PATH", help="文字起こしファイルのパス"
    )
    _add_metadata_arguments(parser)
    return parser


def build_record_parser() -> argparse.ArgumentParser:
    """macOS録音コマンド用の引数パーサーを作成する。"""
    parser = argparse.ArgumentParser(
        description="Macのシステム音声と既定マイクを録音し、停止後に文字起こしと会議ノートを生成します。録音・文字起こし・会議ノートは NOTES_DIR に保存します。"
    )
    _add_metadata_arguments(parser)
    _add_transcribe_only_argument(parser)
    return parser


def _add_metadata_arguments(parser: argparse.ArgumentParser) -> None:
    """会議ノートに付与する共通メタデータ引数を追加する。"""
    parser.add_argument(
        "--title", help="会議タイトル（未指定なら実行時に尋ねる。省略すると要約時に内容から推定する）"
    )
    parser.add_argument(
        "--participant",
        dest="participants",
        action="append",
        default=[],
        metavar="NAME",
        help="参加者名（複数指定可。未指定なら実行時に尋ねる。省略すると要約時に内容から推定する）",
    )
    parser.add_argument(
        "--tag", dest="tags", action="append", default=[], metavar="TAG", help="タグ（複数指定可）"
    )
    parser.add_argument(
        "--date",
        type=_parse_date,
        metavar="YYYY-MM-DD",
        help="会議の日付。未指定なら録音の日時から判断する（保存先の月とファイル名に使う）",
    )


def _parse_date(text: str) -> date:
    """``--date`` の値を日付として読む。"""
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"日付は YYYY-MM-DD の形で指定してください: {text}") from exc


def _add_transcribe_only_argument(parser: argparse.ArgumentParser) -> None:
    """要約を行わず文字起こしで止めるオプションを追加する。"""
    parser.add_argument(
        "--transcribe-only",
        action="store_true",
        help="文字起こしで止め、要約（Claude API）を呼ばない。文字起こしは要約するときと同じく NOTES_DIR/transcripts/YYYY-MM/ に保存する",
    )


def default_title(started_at: datetime | None = None) -> str:
    """``--title`` 未指定時の会議タイトルを、会議の開始日時（不明なら現在時刻）から生成する。"""
    return (started_at or datetime.now()).strftime("meeting-%Y%m%d-%H%M%S")


@dataclass(frozen=True)
class MeetingTime:
    """会議がいつ行われたか。保存先の月・ファイル名・frontmatterの日付に使う。"""

    date: date
    #: 時刻まで分かる場合の開始日時。既定のタイトルに使う。
    started_at: datetime | None
    #: どこから判断したか。推測に頼ったときだけ利用者へ表示する。
    source: str
    #: 録音ディレクトリ名や引数のように確かな情報から決めたか。
    certain: bool


def resolve_meeting_time(args: argparse.Namespace, source_path: Path | None = None) -> MeetingTime:
    """会議の日付を決める。要約を実行した日ではなく、会議が行われた日を返す。

    次の順に調べ、最初に分かったものを使う。

    1. ``--date`` の指定
    2. ``YYYY-MM-DD`` で始まるファイル名（NOTES_DIR に保存した文字起こしと録音）
    3. ファイルの更新日時（録音を書き終えた日時に近い）
    4. いずれも無ければ今日
    """
    explicit = getattr(args, "date", None)
    if explicit is not None:
        return MeetingTime(date=explicit, started_at=None, source="--date の指定", certain=True)

    if source_path is not None:
        match = DATED_FILENAME_PATTERN.match(source_path.name)
        if match is not None:
            try:
                return MeetingTime(
                    date=date.fromisoformat(match.group(1)), started_at=None, source="ファイル名", certain=True
                )
            except ValueError:
                pass

        try:
            modified_at = datetime.fromtimestamp(source_path.stat().st_mtime)
        except OSError:
            pass
        else:
            return MeetingTime(
                date=modified_at.date(), started_at=None, source="ファイルの更新日時", certain=False
            )

    today = datetime.now()
    return MeetingTime(date=today.date(), started_at=None, source="今日の日付", certain=False)


def _report_meeting_time(meeting_time: MeetingTime, report_status: Callable[[str], None]) -> None:
    """推測で決めた会議の日付を、直し方と一緒に知らせる。"""
    if meeting_time.certain:
        return
    report_status(
        f"会議の日付を {meeting_time.date.isoformat()} としました（{meeting_time.source}から判断）。"
        "違う場合は --date YYYY-MM-DD で指定してください。"
    )


def keep_saved_title(args: argparse.Namespace, source_path: Path) -> argparse.Namespace:
    """NOTES_DIR に会議名を付けて保存したものから作り直すときは、``--title`` が無ければその会議名を使う。"""
    if args.title:
        return args
    title = saved_title(source_path.expanduser(), notes_dir=settings.notes_dir)
    if title is None:
        return args
    print(f"会議名は、保存したときの名前を使います: {title}（変えるときは --title で指定してください）")
    return argparse.Namespace(**{**vars(args), "title": title})


def ask_missing_meeting_info(
    args: argparse.Namespace,
    *,
    input_fn: Callable[[str], str] = input,
    interactive: bool | None = None,
) -> argparse.Namespace:
    """引数で指定されなかった会議名と参加者を、その場で尋ねる。

    どちらも任意で、Enterだけなら空のまま返す。空の項目は、要約のときにClaudeが内容から推定する。
    端末から実行していない（標準入力がTTYでない）ときは尋ねない。
    """
    if interactive is None:
        interactive = sys.stdin.isatty()
    if not interactive:
        return args

    title = args.title
    participants = list(args.participants)
    if not title:
        title = _ask(input_fn, "会議名（Enterで省略すると内容から推定）: ") or None
    if not participants:
        answer = _ask(input_fn, "参加者（「、」区切り。Enterで省略すると内容から推定）: ")
        participants = [name.strip() for name in PARTICIPANT_SEPARATORS.split(answer) if name.strip()]
    return argparse.Namespace(**{**vars(args), "title": title, "participants": participants})


def _ask(input_fn: Callable[[str], str], prompt: str) -> str:
    """1行だけ尋ねる。入力が閉じていたら省略として扱う。"""
    try:
        return input_fn(prompt).strip()
    except EOFError:
        return ""
    except KeyboardInterrupt:
        # 入力中の Ctrl+C は、何も始めずに終わる合図として扱う。
        print()
        raise SystemExit(130) from None


def format_transcript(segments: list[Segment]) -> str:
    """話者・時刻付きのSegment列をMarkdownに保存する文字起こし本文へ変換する。"""
    lines: list[str] = []
    for segment in segments:
        speaker = segment.speaker or "不明"
        timestamp = _format_timestamp_range(segment.start, segment.end)
        text = segment.text.strip()
        if text:
            lines.append(f"[{speaker}] {timestamp}: {text}")
    return "\n".join(lines)


def run_pipeline(
    args: argparse.Namespace,
    *,
    stt_provider: SttProvider | None = None,
    analyzer: MeetingAnalyzer | None = None,
    notes_dir: Path | None = None,
) -> Path:
    """文字起こしから要約、Markdown出力までを順に実行する。

    文字起こしは要約の前に ``NOTES_DIR/transcripts/YYYY-MM/`` へ保存する。音声ファイルは元の場所に残し、コピーしない。
    """
    _ensure_providers_configured(stt_provider, analyzer, transcribe_only=args.transcribe_only)
    notes_root = notes_dir or settings.notes_dir
    emit("started", kind="audio", notes_dir=notes_root)
    audio_path = args.audio_path.expanduser()
    # 推測した日付は、料金のかかる文字起こしの前に知らせる。違えば止めて --date で指定し直せる。
    meeting_time = resolve_meeting_time(args, audio_path)
    _report_meeting_time(meeting_time, print)

    # 録音の経路と同じく、発話の無い音声は料金のかかるSTTへ送らない。
    # 利用者のファイルなので削除はしない。
    if is_silent(audio_path):
        raise NoSpeechError(f"発話を検出できませんでした。会議ノートは作成しません: {audio_path}")

    # 途中で失敗しても取得済みを失わないよう、保存先を先に決めて、断片ごとに書き足す。
    metadata = _metadata(args, meeting_time)
    kinds = (TRANSCRIPTS_DIRNAME,) if args.transcribe_only else (SUMMARIES_DIRNAME, TRANSCRIPTS_DIRNAME)
    files = reserve_meeting_files(metadata, notes_dir=notes_root, kinds=kinds)

    print("文字起こし中...")
    emit("transcribing")
    provider = stt_provider if stt_provider is not None else OpenAiSttProvider()
    try:
        segments = _transcribe_audio(
            audio_path,
            provider,
            report_status=print,
            on_part=lambda part: _append_transcript(files.transcript, part),
        )
        transcript = format_transcript(segments)
        if transcript:
            _complete_transcript(metadata, transcript, files.transcript)
    except BaseException:
        if files.transcript.is_file():
            print(_partial_transcript_message(files.transcript))
            _emit_partial_transcript(files.transcript)
        else:
            _discard_transcript(files, notes_root, print)
        raise

    if not transcript:
        _discard_transcript(files, notes_root, print)
        raise NoSpeechError("文字起こし結果が空でした。会議ノートは作成しません。")
    print(f"文字起こしを保存しました: {files.transcript}")
    emit("transcript_saved", path=files.transcript)

    if args.transcribe_only:
        _report_transcribe_only(files.transcript, print)
        return files.transcript
    return _write_analysis_result(
        args, transcript, meeting_time, notes_dir=notes_root, analyzer=analyzer, files=files
    )


def run_note(
    args: argparse.Namespace,
    *,
    analyzer: MeetingAnalyzer | None = None,
    notes_dir: Path | None = None,
) -> Path:
    """保存した文字起こしから、会議ノートを作り直す。

    ``NOTES_DIR/transcripts/YYYY-MM/`` の文字起こしなら、要約を同じ名前で保存し、
    会議名が変わったときは文字起こしと録音の名前も合わせる。
    """
    _ensure_analyzer_configured(analyzer)
    notes_root = notes_dir or settings.notes_dir
    emit("started", kind="note", notes_dir=notes_root)
    transcript_path = args.transcript_path.expanduser()
    transcript = transcript_path.read_text(encoding="utf-8").strip()
    if not transcript:
        raise ValueError(f"文字起こしが空です: {transcript_path}")

    # 文字起こしから作り直すときも、要約した日ではなく会議の日付で保存する。
    meeting_time = resolve_meeting_time(args, transcript_path)
    _report_meeting_time(meeting_time, print)
    return _write_analysis_result(
        args,
        transcript,
        meeting_time,
        notes_dir=notes_root,
        analyzer=analyzer,
        files=files_for_transcript(transcript_path, notes_dir=notes_root),
    )


def run_record(
    args: argparse.Namespace,
    *,
    recorder: AudioRecorder | None = None,
    stt_provider: SttProvider | None = None,
    analyzer: MeetingAnalyzer | None = None,
    notes_dir: Path | None = None,
    on_status: Callable[[str], None] | None = None,
) -> int:
    """録音を1ファイルとして取り、停止後にまとめて文字起こしして会議ノートを保存する。

    録音・文字起こし・要約は、それぞれ ``NOTES_DIR/audio``・``transcripts``・``summaries`` の
    ``YYYY-MM/`` に、同じ名前（拡張子だけ違う）で保存する。
    """
    _ensure_providers_configured(stt_provider, analyzer, transcribe_only=args.transcribe_only)
    notes_root = notes_dir or settings.notes_dir
    # 日をまたいで録音・文字起こしをしても、録音を始めた日の会議として保存する。
    started_at = datetime.now()
    meeting_time = (
        resolve_meeting_time(args)
        if getattr(args, "date", None) is not None
        else MeetingTime(date=started_at.date(), started_at=started_at, source="録音の開始日時", certain=True)
    )
    # 録音中は、会議名が決まる前なので作業用のディレクトリに書く。秒まで含めて、録り直しと重ならないようにする。
    work_dir = _recording_work_dir(notes_root, meeting_time, started_at)
    recording_path = work_dir / RECORDING_FILENAME
    active_recorder = recorder if recorder is not None else MacOsAudioRecorder()

    def report_status(message: str) -> None:
        print(message)
        if on_status is not None:
            on_status(message)

    emit("started", kind="record", notes_dir=notes_root)
    report_status(f"保存先: {notes_root}")
    report_status("録音中... 停止すると文字起こしと会議ノートを生成します。")
    try:
        exit_code = active_recorder.record(work_dir, settings.recording_block_seconds)
    except KeyboardInterrupt:
        # 停止を待つ間にもう一度止められた。録り直せない録音は残し、隠しディレクトリの中なので場所を伝える。
        if recording_path.is_file():
            report_status(_kept_recording_message(recording_path))
        else:
            _remove_directory(work_dir, notes_root, report_status)
        raise
    if active_recorder.interrupted and not recording_path.is_file():
        # 録音が始まる前に止めた。失敗でも発話なしでもないため、何も知らせない。
        _remove_directory(work_dir, notes_root, report_status)
        return EXIT_INTERRUPTED
    emit("recording_stopped")

    # 権限拒否や画面スリープによる中断は、録音ヘルパーのstderrにしか理由が出ない。
    reason = active_recorder.last_error or f"終了コード {exit_code}"
    if exit_code != EXIT_SUCCESS and not recording_path.is_file():
        _remove_directory(work_dir, notes_root, report_status)
        report_status(f"録音に失敗しました: {reason}")
        emit("failed", message=f"録音に失敗しました: {reason}")
        return EXIT_FAILED
    if exit_code != EXIT_SUCCESS:
        # 理由は録音ヘルパーが既に表示しているため、画面には続きだけを出す。
        recorded = _format_duration(read_info(recording_path))
        report_status(f"録音は途中で終了しましたが、取得できた{recorded}から会議ノートを作成します。")

    if not recording_path.is_file() or is_silent(recording_path):
        _remove_directory(work_dir, notes_root, report_status)
        report_status("発話を検出できませんでした。会議ノートは作成せず、録音データは破棄しました。")
        emit("no_speech", message="発話を検出できませんでした。会議ノートは作成せず、録音データは破棄しました。")
        return EXIT_NO_SPEECH

    kinds = (TRANSCRIPTS_DIRNAME, AUDIO_DIRNAME) if args.transcribe_only else KINDS
    try:
        files = reserve_meeting_files(_metadata(args, meeting_time), notes_dir=notes_root, kinds=kinds)
        recording_path.replace(files.audio)
    except OSError as exc:
        # 録り直せない録音は、隠しディレクトリの中に残っている。場所を伝え、アプリからもやり直せるようにする。
        message = f"録音を保存先へ移せませんでした: {exc}"
        report_status(f"{message}\n{_kept_recording_message(recording_path)}")
        emit("audio_saved", path=recording_path)
        emit("failed", message=message)
        return EXIT_FAILED
    _remove_directory(work_dir, notes_root, report_status)
    report_status(f"録音を保存しました: {files.audio}")
    emit("audio_saved", path=files.audio)

    report_status("文字起こし中...")
    emit("transcribing")
    transcription_started = time.monotonic()
    provider = stt_provider if stt_provider is not None else OpenAiSttProvider()

    def keep_segments(segments: list[Segment]) -> None:
        # 途中で失敗しても取得済みを失わないよう、断片ごとに書き足す。
        _append_transcript(files.transcript, segments)

    try:
        segments = _transcribe_audio(files.audio, provider, report_status=report_status, on_part=keep_segments)
        transcript = format_transcript(segments)
        if transcript:
            _complete_transcript(_metadata(args, meeting_time), transcript, files.transcript)
    except SttError as exc:
        # 録音も、途中までの文字起こしも残す。どちらからでもやり直せる。
        report_status(_transcription_failure_message(exc, files.audio, files.transcript))
        _emit_partial_transcript(files.transcript)
        emit("failed", message=f"文字起こしに失敗しました: {exc}")
        return EXIT_FAILED
    except BaseException:
        _emit_partial_transcript(files.transcript)
        raise

    if not transcript:
        # 無音判定を通った録音なので、STT の取りこぼしでも空になりうる。録り直せない録音は消さない。
        _discard_transcript(files, notes_root, report_status)
        report_status(_empty_transcript_message(files.audio))
        emit("no_speech", message="文字起こし結果が空でした。会議ノートは作成していません。")
        return EXIT_NO_SPEECH

    report_status(f"文字起こしを保存しました: {files.transcript}（所要 {_elapsed(transcription_started)}）")
    emit("transcript_saved", path=files.transcript)
    if args.transcribe_only:
        _report_transcribe_only(files.transcript, report_status)
        return EXIT_SUCCESS
    _write_analysis_result(
        args,
        transcript,
        meeting_time,
        notes_dir=notes_root,
        analyzer=analyzer,
        report_status=report_status,
        files=files,
    )
    return EXIT_SUCCESS


def _transcribe_audio(
    path: Path,
    provider: SttProvider,
    *,
    report_status: Callable[[str], None],
    on_part: Callable[[list[Segment]], None] | None = None,
) -> list[Segment]:
    """音声全体を文字起こしする。API の上限を超える場合は分割し、断片を並行して送る。

    ``on_part`` は断片ごとに、録音全体の時刻へ補正した結果を元の順序で呼ぶ。
    """
    with tempfile.TemporaryDirectory(prefix="local-meeting-notes-") as work_dir:
        parts = split_for_transcription(path, parts_dir=Path(work_dir), on_status=report_status)
        audio_paths = [
            compress_for_transcription(
                part.path, max_bytes=MAX_FILE_SIZE_BYTES, work_dir=Path(work_dir), on_status=report_status
            )
            for part in parts
        ]

        # APIの応答待ちは数分に及ぶ。待っている理由が分かる表示を最後に出しておく。
        concurrency = f" ({len(parts)}本を並行して処理)" if len(parts) > 1 else ""
        report_status(f"文字起こしAPIへ送信中...{concurrency} 完了まで数分かかることがあります")

        started = time.monotonic()
        progress = _TranscriptionProgress([_audio_seconds(part.path) for part in parts], report_status)
        segments: list[Segment] = []
        # 1本が失敗したら、送り直しを待っている他の断片もやめさせる。待ち続けるとプロセスが終われない。
        cancelled = Event()
        executor = ThreadPoolExecutor(max_workers=min(TRANSCRIPTION_WORKERS, len(parts)))
        interrupted = False
        try:
            futures = [
                executor.submit(
                    _transcribe_with_retry,
                    provider,
                    audio_path,
                    on_progress=progress.tracker(index),
                    report_status=report_status,
                    label=f" ({index + 1}/{len(parts)})" if len(parts) > 1 else "",
                    cancelled=cancelled,
                )
                for index, audio_path in enumerate(audio_paths)
            ]
            try:
                # 結果は元の順序で取り出す。先頭の断片が終わればその場で確定でき、
                # 途中で失敗しても、それより前の断片は呼び出し元へ渡っている。
                for number, (part, future) in enumerate(zip(parts, futures), start=1):
                    part_segments = _shift_segments(future.result(), part.start_seconds)
                    if len(parts) > 1:
                        report_status(f"文字起こし完了 ({number}/{len(parts)}) {_elapsed(started)}")
                    if on_part is not None:
                        on_part(part_segments)
                    segments.extend(part_segments)
            except BaseException as exc:
                interrupted = isinstance(exc, KeyboardInterrupt)
                cancelled.set()
                executor.shutdown(wait=False, cancel_futures=True)
                raise
        finally:
            # 停止操作のときは、送信中のAPIの応答を待たずに抜ける。
            executor.shutdown(wait=not interrupted)
        return segments


def _transcribe_with_retry(
    provider: SttProvider,
    path: Path,
    *,
    on_progress: ProgressCallback,
    report_status: Callable[[str], None],
    label: str = "",
    cancelled: Event | None = None,
) -> list[Segment]:
    """1本を文字起こしする。通信が切れたときは、間隔を延ばしながら送り直す。

    スリープ中はこの処理も止まっているため、PCを開いたあとに続きから送り直すことになる。
    待っても回復しない失敗（キーの誤りや残高不足など）は送り直さない。
    ``cancelled`` が立ったら、送り直しの待ちをやめて失敗として返す。
    """
    cancelled = cancelled if cancelled is not None else Event()
    for delay in RETRY_DELAYS_SECONDS:
        try:
            return provider.transcribe(path, on_progress=on_progress)
        except SttConnectionError as exc:
            if cancelled.is_set():
                raise
            report_status(f"{exc}{label}\n{_format_seconds(delay)}後に送り直します。")
            if cancelled.wait(delay):
                raise
    try:
        return provider.transcribe(path, on_progress=on_progress)
    except SttConnectionError as exc:
        raise SttConnectionError(
            f"{exc}（{len(RETRY_DELAYS_SECONDS)}回送り直しましたが、つながりませんでした）"
        ) from exc


class _TranscriptionProgress:
    """並行して文字起こし中の断片の進み具合をまとめ、間引いて表示する。"""

    def __init__(
        self,
        durations: list[float | None],
        report_status: Callable[[str], None],
        *,
        interval: float = PROGRESS_INTERVAL_SECONDS,
    ) -> None:
        self._durations = durations
        # 長さの分からない断片があると割合を出せないため、そのときは表示しない。
        self._total = sum(durations) if durations and all(d is not None for d in durations) else None
        self._done = [0.0] * len(durations)
        self._report_status = report_status
        self._interval = interval
        self._lock = Lock()
        self._last_reported_at = time.monotonic()
        self._last_step = 0

    def tracker(self, index: int) -> Callable[[float], None]:
        """断片 ``index`` の進み具合を受け取るコールバックを返す。"""
        return lambda seconds: self._update(index, seconds)

    def _update(self, index: int, seconds: float) -> None:
        if not self._total:
            return
        with self._lock:
            limit = self._durations[index] or 0.0
            self._done[index] = max(self._done[index], min(seconds, limit))
            done = sum(self._done)
            percent = min(100, int(done / self._total * 100))
            now = time.monotonic()
            # 毎回出すと流れすぎるので、10%進んだか一定時間経ったときだけ表示する。
            if percent // 10 <= self._last_step and now - self._last_reported_at < self._interval:
                return
            self._last_step = max(self._last_step, percent // 10)
            self._last_reported_at = now
            self._report_status(
                f"文字起こし中... {percent}% ({_format_seconds(done)} / {_format_seconds(self._total)})"
            )
            emit("progress", percent=percent)


def _audio_seconds(path: Path) -> float | None:
    """音声の長さ（秒）を返す。取得できない場合はNone。"""
    info = read_info(path)
    return info.duration_seconds if info is not None else audio_duration_seconds(path)


def _elapsed(started: float) -> str:
    """経過時間を「3分05秒」の形で返す。"""
    return _format_seconds(time.monotonic() - started)


def _format_seconds(seconds: float) -> str:
    """秒数を「3分05秒」の形で返す。"""
    whole = int(seconds)
    return f"{whole // 60}分{whole % 60:02d}秒"


def _shift_segments(segments: list[Segment], offset: float) -> list[Segment]:
    """分割した音声の時刻を、録音全体の時刻へ補正する。"""
    if not offset:
        return segments
    return [
        replace(
            segment,
            start=None if segment.start is None else segment.start + offset,
            end=None if segment.end is None else segment.end + offset,
        )
        for segment in segments
    ]


def _ensure_providers_configured(
    stt_provider: SttProvider | None,
    analyzer: MeetingAnalyzer | None,
    *,
    transcribe_only: bool = False,
) -> None:
    """処理を始める前に、設定不足で必ず失敗する状態を見つけて止める。

    1時間録音したあとにキーの不備で会議ノートを作れない、という事態を避ける。
    ファイル入力の経路でも同じ検査を通し、tracebackではなく同じ案内で止める。
    文字起こしで止める場合は、要約側の設定は不要。
    """
    if stt_provider is None and not settings.openai_api_key:
        raise SttError("OPENAI_API_KEY が設定されていません。.env を確認してください。")
    if not transcribe_only:
        _ensure_analyzer_configured(analyzer)


def _ensure_analyzer_configured(analyzer: MeetingAnalyzer | None) -> None:
    """要約に使うキーとモデルの設定が揃っているか検査する。"""
    if analyzer is None:
        # 生成時にキーとモデルの不足を検査するため、ここで一度作って捨てる。
        create_default_analyzer()


def _format_duration(info: WavInfo | None) -> str:
    """録音の長さを表示用の文字列にする。読み取れない場合は「ぶん」と濁す。"""
    if info is None:
        return "ぶん"
    minutes, seconds = divmod(int(info.duration_seconds), 60)
    return f"{minutes}分{seconds:02d}秒ぶん"


def _append_transcript(path: Path, segments: list[Segment]) -> None:
    """確定した文字起こしをファイルへ書き足す。失敗しても後続の処理は続ける。"""
    lines = format_transcript(segments)
    if not lines:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as transcript_file:
            transcript_file.write(f"{lines}\n")
    except OSError:
        # 1行も書けなかった空のファイルを、途中までの文字起こしとして案内しない。
        with suppress(OSError):
            if path.stat().st_size == 0:
                path.unlink()


def _complete_transcript(metadata: MeetingMetadata, transcript: str, path: Path) -> None:
    """断片ごとの書き足しに漏れがあれば、全文を書き直す。書けなければ、保存できた扱いにせず理由を伝える。"""
    try:
        if path.read_text(encoding="utf-8") == f"{transcript}\n":
            return
    except (OSError, UnicodeDecodeError):
        pass
    # 途中まで書けたファイルを失わないよう、別の名前で書き終えてから置き換える。
    whole = path.with_name(f".{path.name}.tmp")
    try:
        whole.unlink(missing_ok=True)
        write_transcript(metadata, transcript, path=whole)
        whole.replace(path)
    except OSError as exc:
        with suppress(OSError):
            whole.unlink()
        raise SttError(f"文字起こしを保存できませんでした: {exc}") from exc


def _transcription_failure_message(error: SttError, recording_path: Path, transcript_path: Path) -> str:
    """文字起こしの失敗理由と、やり直す手立てをまとめて伝える。"""
    lines = [f"文字起こしに失敗しました: {error}"]
    if transcript_path.is_file():
        lines.append(_partial_transcript_message(transcript_path))
    lines.append(f"録音も残してあります。`python -m app.cli {recording_path}` で最初からやり直せます。")
    return "\n".join(lines)


def _partial_transcript_message(transcript_path: Path) -> str:
    """途中までの文字起こしの保存先と、そこから会議ノートを作る手立てを伝える。"""
    return (
        f"途中までの文字起こしを保存しました: {transcript_path}\n"
        f"`python -m app note {transcript_path}` で、そこまでの会議ノートを作れます。"
    )


def _kept_recording_message(recording_path: Path) -> str:
    """作業用ディレクトリに残した録音の場所と、そこから会議ノートを作る手立てを伝える。"""
    return (
        f"録音は残してあります: {recording_path}\n"
        f"`python -m app.cli {recording_path}` で会議ノートを作れます。"
    )


def _recording_work_dir(notes_dir: Path, meeting_time: MeetingTime, started_at: datetime) -> Path:
    """録音中に使う作業用ディレクトリを返す。録音の保存先と同じ月のディレクトリの中に作る。"""
    month = month_directory(notes_dir, AUDIO_DIRNAME, meeting_time.date)
    return month / started_at.strftime(".recording-%Y%m%d%H%M%S")


def _remove_directory(directory: Path, notes_dir: Path, report_status: Callable[[str], None]) -> None:
    """録音の作業用ディレクトリを削除する。失敗しても処理は続ける。"""
    if directory.exists():
        try:
            shutil.rmtree(directory)
        except OSError as exc:
            report_status(f"録音データを削除できませんでした: {directory}（{exc}）")
            return
    _prune_empty_directories(directory.parent, notes_dir)


def _discard_transcript(files: MeetingFiles, notes_dir: Path, report_status: Callable[[str], None]) -> None:
    """中身の無い文字起こしを削除する。録音は残す。失敗しても処理は続ける。"""
    try:
        files.transcript.unlink(missing_ok=True)
    except OSError as exc:
        report_status(f"空の文字起こしを削除できませんでした: {files.transcript}（{exc}）")
    for path in (files.summary, files.transcript):
        _prune_empty_directories(path.parent, notes_dir)


def _empty_transcript_message(recording_path: Path) -> str:
    """文字起こしが空だったことと、残した録音からやり直す手立てを伝える。"""
    return (
        "文字起こし結果が空でした。会議ノートは作成していません。\n"
        f"録音は残してあります: {recording_path}\n"
        f"`python -m app.cli {recording_path}` で文字起こしからやり直せます。"
    )


def _prune_empty_directories(directory: Path, notes_dir: Path) -> None:
    """空になった月や種類のディレクトリを、NOTES_DIR の手前まで消す。中身があれば残す。"""
    root = notes_dir.resolve()
    current = directory.resolve()
    while current != root and root in current.parents:
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


def _report_transcribe_only(transcript_path: Path, report_status: Callable[[str], None]) -> None:
    """要約をしなかったことと、あとから会議ノートを作る手順を知らせる。"""
    report_status(f"要約は行っていません。`python -m app note {transcript_path}` で会議ノートを作れます。")


def _metadata(
    args: argparse.Namespace, meeting_time: MeetingTime, analysis: MeetingAnalysis | None = None
) -> MeetingMetadata:
    """会議ノートのメタデータを組み立てる。

    会議名と参加者は、引数（または入力）を優先し、無ければ要約時にClaudeが推定した値を使う。
    """
    inferred_title = analysis.title if analysis is not None else None
    inferred_participants = analysis.participants if analysis is not None else []
    return MeetingMetadata(
        title=args.title or inferred_title or _default_title_for(meeting_time),
        date=meeting_time.date,
        participants=args.participants or inferred_participants,
        tags=args.tags,
    )


def _report_inferred_info(
    args: argparse.Namespace, analysis: MeetingAnalysis, report_status: Callable[[str], None]
) -> None:
    """内容から推定した会議名・参加者を知らせる。指定された項目は推定を使わないので知らせない。"""
    if not args.title and analysis.title:
        report_status(f"会議名を内容から推定しました: {analysis.title}")
    if not args.participants and analysis.participants:
        report_status(f"参加者を内容から推定しました: {'、'.join(analysis.participants)}")


def _default_title_for(meeting_time: MeetingTime) -> str:
    """会議の日時から既定のタイトルを作る。時刻が分からなければ日付だけにする。

    要約を実行した時刻を使うと、ファイル名の日付とタイトルの日付が食い違うため。
    """
    if meeting_time.started_at is not None:
        return default_title(meeting_time.started_at)
    return meeting_time.date.strftime("meeting-%Y%m%d")


def _write_analysis_result(
    args: argparse.Namespace,
    transcript: str,
    meeting_time: MeetingTime,
    *,
    notes_dir: Path,
    analyzer: MeetingAnalyzer | None,
    report_status: Callable[[str], None] = print,
    files: MeetingFiles | None = None,
) -> Path:
    """文字起こし全文を分析して会議ノートを保存する。

    ``files`` を渡すと、要約を文字起こし・録音と同じ名前で保存する。
    会議名が内容から決まったときは、文字起こしと録音もその名前へ移す。
    """
    report_status("要約・タスクを抽出中...")
    emit("summarizing")
    started = time.monotonic()
    meeting_analyzer = analyzer if analyzer is not None else create_default_analyzer()
    analysis = _analyze_with_retry(meeting_analyzer, transcript, report_status)

    _report_inferred_info(args, analysis, report_status)
    report_status("Markdownを書き出し中...")
    metadata = _metadata(args, meeting_time, analysis)

    summary_path: Path | None = None
    if files is not None:
        aligned = align_meeting_files(files, metadata, notes_dir=notes_dir)
        if aligned != files:
            report_status(f"文字起こしと録音を会議名に合わせて移しました: {aligned.transcript}")
            if aligned.audio.is_file():
                emit("audio_saved", path=aligned.audio)
            if aligned.transcript.is_file():
                emit("transcript_saved", path=aligned.transcript)
        # 同じ文字起こしから作り直したときは、前の会議ノートを上書きせず連番を付ける。
        if not aligned.summary.exists():
            summary_path = aligned.summary
    output_path = write_meeting_note(metadata, analysis, notes_dir=notes_dir, path=summary_path)

    report_status(f"会議ノートを保存しました: {output_path}（要約の所要 {_elapsed(started)}）")
    emit("note_saved", path=output_path)
    return output_path


def _analyze_with_retry(
    analyzer: MeetingAnalyzer, transcript: str, report_status: Callable[[str], None]
) -> MeetingAnalysis:
    """文字起こしを要約する。通信が切れたときは、文字起こしと同じ間隔で送り直す。

    待っても回復しない失敗（キーの誤りや残高不足など）は送り直さない。
    """
    for delay in RETRY_DELAYS_SECONDS:
        try:
            return analyzer.analyze(transcript)
        except LlmConnectionError as exc:
            report_status(f"{exc}\n{_format_seconds(delay)}後に送り直します。")
            time.sleep(delay)
    try:
        return analyzer.analyze(transcript)
    except LlmConnectionError as exc:
        raise LlmConnectionError(
            f"{exc}（{len(RETRY_DELAYS_SECONDS)}回送り直しましたが、つながりませんでした）"
        ) from exc


def _emit_partial_transcript(path: Path) -> None:
    """途中までの文字起こしが残っていれば知らせる。"""
    if path.is_file():
        emit("transcript_saved", path=path)


def _format_timestamp_range(start: float | None, end: float | None) -> str:
    """開始・終了秒を表示用の時刻範囲に変換する。"""
    if start is None and end is None:
        return "時刻不明"
    start_text = f"{start:.2f}s" if start is not None else "不明"
    end_text = f"{end:.2f}s" if end is not None else "不明"
    return f"{start_text}–{end_text}"


def main(argv: Sequence[str] | None = None) -> int:
    """CLIを実行する。"""
    arguments = list(sys.argv[1:] if argv is None else argv)
    try:
        with prevent_idle_sleep():
            return _dispatch(arguments)
    except KeyboardInterrupt:
        return EXIT_INTERRUPTED


def run() -> NoReturn:
    """CLIを実行し、終了コードでプロセスを終える。"""
    code = main()
    if code == EXIT_INTERRUPTED:
        # 通常の終了は送信中の文字起こしスレッドを待つため、出力を書き切って直ちに終える。
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(code)
    raise SystemExit(code)


def _dispatch(arguments: list[str]) -> int:
    """サブコマンドに応じて処理を振り分け、終了コードを返す。"""
    try:
        # 会議名・参加者が引数に無ければ、処理を始める前に尋ねる（任意）。
        if arguments[:1] == ["record"]:
            args = ask_missing_meeting_info(build_record_parser().parse_args(arguments[1:]))
            return run_record(args)
        if arguments[:1] == ["note"]:
            args = build_note_parser().parse_args(arguments[1:])
            run_note(ask_missing_meeting_info(keep_saved_title(args, args.transcript_path)))
            return 0
        args = build_parser().parse_args(arguments)
        run_pipeline(ask_missing_meeting_info(keep_saved_title(args, args.audio_path)))
    except NoSpeechError as exc:
        # 失敗ではなく、録音の経路と同じ「発話なし」の結果として伝える。
        print(exc)
        emit("no_speech", message=str(exc))
        return EXIT_NO_SPEECH
    except (AudioCaptureError, SttError, LlmError, OSError, ValueError) as exc:
        # 想定済みの失敗は、traceback ではなく理由だけを表示する。
        print(f"エラー: {exc}", file=sys.stderr)
        emit("failed", message=str(exc))
        return 1
    return 0


if __name__ == "__main__":
    run()
