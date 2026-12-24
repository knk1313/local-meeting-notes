"""会議分析結果をMarkdownファイルへ変換して保存する。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from app.llm import MeetingAnalysis
from app.settings import settings


TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "meeting_note.md"
INVALID_FILENAME_CHARACTERS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
#: 保存したファイルの名前（拡張子を除く）。``YYYY-MM-DD-会議名`` の形にする。
SAVED_STEM_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}-(.+)")
#: 会議名が決まる前に付ける、日時だけの仮の会議名（同じ名前があったときの連番付きを含む）。
PROVISIONAL_TITLE_PATTERN = re.compile(r"meeting-\d{8}(-\d{6})?(-\d+)?")
PLACEHOLDER_PATTERN = re.compile(r"\{\{(\w+)\}\}")

#: NOTES_DIR の下で、Claudeの要約（会議ノート）を置くディレクトリ名。
SUMMARIES_DIRNAME = "summaries"
#: NOTES_DIR の下で、素の文字起こしを置くディレクトリ名。
TRANSCRIPTS_DIRNAME = "transcripts"
#: NOTES_DIR の下で、録音（WAV）を置くディレクトリ名。
AUDIO_DIRNAME = "audio"
#: 保存先の種類。どれも ``NOTES_DIR/<種類>/YYYY-MM/`` に置く。
KINDS = (SUMMARIES_DIRNAME, TRANSCRIPTS_DIRNAME, AUDIO_DIRNAME)

SUMMARY_EXTENSION = ".md"
TRANSCRIPT_EXTENSION = ".transcript.txt"
AUDIO_EXTENSION = ".wav"


@dataclass(frozen=True)
class MeetingMetadata:
    """会議ノートのfrontmatterに記録するメタデータ。"""

    title: str
    date: date
    participants: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)


def render_meeting_note(
    metadata: MeetingMetadata,
    analysis: MeetingAnalysis,
    *,
    template_path: Path = TEMPLATE_PATH,
) -> str:
    """メタデータと会議分析からMarkdown本文を生成する。文字起こしは含めない。"""
    try:
        template = template_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"出力テンプレートを読み込めません: {template_path}") from exc

    values = {
        "title": json.dumps(metadata.title, ensure_ascii=False),
        "date": metadata.date.isoformat(),
        "participants": json.dumps(metadata.participants, ensure_ascii=False),
        "tags": json.dumps(metadata.tags, ensure_ascii=False),
        "summary": _render_list(analysis.summary),
        "decisions": _render_list(analysis.decisions),
        "open_questions": _render_list(analysis.open_questions),
        "tasks": _render_tasks(analysis),
    }

    for name in values:
        if f"{{{{{name}}}}}" not in template:
            raise ValueError(f"出力テンプレートに {{{{{name}}}}} がありません: {template_path}")

    # 一度の走査で差し込み、差し込んだ文字列を次の置換の対象にしない。
    # 順に置換すると、要約や会議名に {{tasks}} のような文字列が含まれる場合に、
    # そこへ別の欄の内容が展開されてしまう。
    filled = PLACEHOLDER_PATTERN.sub(lambda match: values.get(match.group(1), match.group(0)), template)
    return filled.rstrip() + "\n"


@dataclass(frozen=True)
class MeetingFiles:
    """1つの会議の要約・文字起こし・録音の保存先。3つとも同じ名前（拡張子だけ違う）にする。"""

    summary: Path
    transcript: Path
    audio: Path


def reserve_meeting_files(
    metadata: MeetingMetadata,
    *,
    notes_dir: Path | None = None,
    kinds: tuple[str, ...] = KINDS,
) -> MeetingFiles:
    """会議の日付と会議名から3つの保存先を決める。ファイルは作らない。

    ``kinds`` に挙げた種類について、月のディレクトリを作り、どれとも名前が重ならないよう必要なら連番を付ける。
    """
    base = notes_dir if notes_dir is not None else settings.notes_dir
    for kind in kinds:
        _ensure_directory(month_directory(base, kind, metadata.date))
    for suffix in range(1, 10_000):
        files = _files_named(base, metadata, suffix)
        if not any(_path_of(files, kind).exists() for kind in kinds):
            return files

    raise RuntimeError("保存先のファイル名を決定できません。")


def align_meeting_files(
    files: MeetingFiles, metadata: MeetingMetadata, *, notes_dir: Path | None = None
) -> MeetingFiles:
    """会議名が決まったあとに、保存済みの文字起こしと録音を会議名に合った名前へ移す。

    すでに会議名どおりの名前なら、何も移さずにそのまま返す。
    """
    base = notes_dir if notes_dir is not None else settings.notes_dir
    if _matches(files, base, metadata):
        return files

    existing = tuple(kind for kind in (TRANSCRIPTS_DIRNAME, AUDIO_DIRNAME) if _path_of(files, kind).exists())
    moved = reserve_meeting_files(metadata, notes_dir=base, kinds=(SUMMARIES_DIRNAME, *existing))
    for kind in existing:
        _path_of(files, kind).replace(_path_of(moved, kind))
    return moved


def files_for_transcript(path: Path, *, notes_dir: Path | None = None) -> MeetingFiles | None:
    """``NOTES_DIR/transcripts/YYYY-MM/`` にある文字起こしから、同じ名前の要約と録音の保存先を返す。

    それ以外の場所にある文字起こしなら ``None`` を返す。
    """
    base = notes_dir if notes_dir is not None else settings.notes_dir
    resolved = path.resolve()
    month = resolved.parent
    if month.parent != (base / TRANSCRIPTS_DIRNAME).resolve() or not resolved.name.endswith(TRANSCRIPT_EXTENSION):
        return None
    stem = resolved.name[: -len(TRANSCRIPT_EXTENSION)]
    return MeetingFiles(
        summary=base / SUMMARIES_DIRNAME / month.name / f"{stem}{SUMMARY_EXTENSION}",
        transcript=resolved,
        audio=base / AUDIO_DIRNAME / month.name / f"{stem}{AUDIO_EXTENSION}",
    )


def saved_title(path: Path, *, notes_dir: Path | None = None) -> str | None:
    """NOTES_DIR に保存した文字起こしか録音の名前から、会議名を返す。

    それ以外の場所のファイルと、日時だけの仮の名前なら ``None`` を返す。
    """
    base = notes_dir if notes_dir is not None else settings.notes_dir
    resolved = path.resolve()
    for kind, extension in ((TRANSCRIPTS_DIRNAME, TRANSCRIPT_EXTENSION), (AUDIO_DIRNAME, AUDIO_EXTENSION)):
        if resolved.parent.parent != (base / kind).resolve() or not resolved.name.endswith(extension):
            continue
        match = SAVED_STEM_PATTERN.fullmatch(resolved.name.removesuffix(extension))
        if match is not None and PROVISIONAL_TITLE_PATTERN.fullmatch(match.group(1)) is None:
            return match.group(1)
    return None


def write_meeting_note(
    metadata: MeetingMetadata,
    analysis: MeetingAnalysis,
    *,
    notes_dir: Path | None = None,
    path: Path | None = None,
) -> Path:
    """会議ノートを ``NOTES_DIR/summaries/YYYY-MM/`` へ書き出し、保存先パスを返す。

    月は会議の日付（``metadata.date``）で決める。要約を実行した日ではない。
    ``path`` を渡せばそこへ書く。渡さなければ、要約の中で重ならない名前を選ぶ。
    """
    content = render_meeting_note(metadata, analysis)
    if path is None:
        path = reserve_meeting_files(metadata, notes_dir=notes_dir, kinds=(SUMMARIES_DIRNAME,)).summary
    return _write_new(path, content)


def write_transcript(
    metadata: MeetingMetadata,
    transcript: str,
    *,
    notes_dir: Path | None = None,
    path: Path | None = None,
) -> Path:
    """文字起こしを ``NOTES_DIR/transcripts/YYYY-MM/`` へ書き出し、保存先パスを返す。"""
    if path is None:
        path = reserve_meeting_files(metadata, notes_dir=notes_dir, kinds=(TRANSCRIPTS_DIRNAME,)).transcript
    return _write_new(path, transcript.rstrip() + "\n")


def month_directory(notes_dir: Path, kind: str, meeting_date: date) -> Path:
    """種類（要約・文字起こし・録音）と会議の月から、保存先ディレクトリを返す。作成はしない。"""
    return notes_dir / kind / meeting_date.strftime("%Y-%m")


def _ensure_directory(directory: Path) -> Path:
    """ディレクトリが無ければ作る。"""
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _files_named(notes_dir: Path, metadata: MeetingMetadata, suffix: int) -> MeetingFiles:
    """連番を決めたときの、3つの保存先を返す。"""
    return MeetingFiles(
        summary=month_directory(notes_dir, SUMMARIES_DIRNAME, metadata.date)
        / _filename(metadata, suffix, SUMMARY_EXTENSION),
        transcript=month_directory(notes_dir, TRANSCRIPTS_DIRNAME, metadata.date)
        / _filename(metadata, suffix, TRANSCRIPT_EXTENSION),
        audio=month_directory(notes_dir, AUDIO_DIRNAME, metadata.date) / _filename(metadata, suffix, AUDIO_EXTENSION),
    )


def _matches(files: MeetingFiles, notes_dir: Path, metadata: MeetingMetadata) -> bool:
    """保存先が、会議の日付と会議名から作る名前（連番付きを含む）になっているか。"""
    month = month_directory(notes_dir, TRANSCRIPTS_DIRNAME, metadata.date)
    if files.transcript.parent.resolve() != month.resolve():
        return False
    stem = files.transcript.name[: -len(TRANSCRIPT_EXTENSION)]
    expected = _filename(metadata, 1, "")
    return re.fullmatch(rf"{re.escape(expected)}(-\d+)?", stem) is not None


def _path_of(files: MeetingFiles, kind: str) -> Path:
    """種類の名前から、その保存先を返す。"""
    return {SUMMARIES_DIRNAME: files.summary, TRANSCRIPTS_DIRNAME: files.transcript, AUDIO_DIRNAME: files.audio}[kind]


def _write_new(path: Path, content: str) -> Path:
    """既存のファイルを上書きせずに書き出す。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="\n") as output_file:
        output_file.write(content)
    return path


def _render_list(items: list[str]) -> str:
    """文字列一覧をMarkdownの箇条書きへ変換する。"""
    if not items:
        return "なし"
    return "\n".join(f"- {item}" for item in items)


def _render_tasks(analysis: MeetingAnalysis) -> str:
    """タスク一覧をMarkdownのチェックボックス形式へ変換する。"""
    if not analysis.tasks:
        return "なし"

    rendered_tasks: list[str] = []
    for task in analysis.tasks:
        details = []
        if task.assignee:
            details.append(f"担当: {task.assignee}")
        if task.due_date:
            details.append(f"期限: {task.due_date}")
        detail_text = f"（{'、'.join(details)}）" if details else ""
        rendered_tasks.append(f"- [ ] {task.title}{detail_text}")
    return "\n".join(rendered_tasks)


def _filename(metadata: MeetingMetadata, suffix: int, extension: str) -> str:
    """日付・会議名・連番から衝突しない候補ファイル名を生成する。"""
    title = INVALID_FILENAME_CHARACTERS.sub("-", metadata.title).strip(" .-")
    normalized_title = re.sub(r"[-\s]+", "-", title) or "meeting"
    serial = "" if suffix == 1 else f"-{suffix}"
    return f"{metadata.date.isoformat()}-{normalized_title}{serial}{extension}"
