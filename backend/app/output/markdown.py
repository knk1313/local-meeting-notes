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
PLACEHOLDER_PATTERN = re.compile(r"\{\{(\w+)\}\}")

#: NOTES_DIR の下で、Claudeの要約（会議ノート）を置くディレクトリ名。
SUMMARIES_DIRNAME = "summaries"
#: NOTES_DIR の下で、素の文字起こしを置くディレクトリ名。
TRANSCRIPTS_DIRNAME = "transcripts"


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


def write_meeting_note(
    metadata: MeetingMetadata,
    analysis: MeetingAnalysis,
    *,
    notes_dir: Path | None = None,
) -> Path:
    """会議ノートを ``NOTES_DIR/summaries/YYYY-MM/`` へ書き出し、保存先パスを返す。

    月は会議の日付（``metadata.date``）で決める。要約を実行した日ではない。
    """
    content = render_meeting_note(metadata, analysis)
    destination = _destination(notes_dir, SUMMARIES_DIRNAME, metadata.date)
    return _write_unique(destination, metadata, ".md", content)


def write_transcript(
    metadata: MeetingMetadata,
    transcript: str,
    *,
    notes_dir: Path | None = None,
) -> Path:
    """文字起こしだけを ``NOTES_DIR/transcripts/YYYY-MM/`` へ書き出し、保存先パスを返す。要約は行わない。"""
    destination = _destination(notes_dir, TRANSCRIPTS_DIRNAME, metadata.date)
    return _write_unique(destination, metadata, ".transcript.txt", transcript.rstrip() + "\n")


def month_directory(notes_dir: Path, kind: str, meeting_date: date) -> Path:
    """種類（要約か文字起こしか）と会議の月から、保存先ディレクトリを返す。作成はしない。"""
    return notes_dir / kind / meeting_date.strftime("%Y-%m")


def _destination(notes_dir: Path | None, kind: str, meeting_date: date) -> Path:
    """出力先ディレクトリを解決し、無ければ作る。"""
    base = notes_dir if notes_dir is not None else settings.notes_dir
    destination = month_directory(base, kind, meeting_date)
    destination.mkdir(parents=True, exist_ok=True)
    return destination


def _write_unique(destination: Path, metadata: MeetingMetadata, extension: str, content: str) -> Path:
    """既存ファイルを上書きしないよう、連番を付けて書き出す。"""
    for suffix in range(1, 10_000):
        candidate = destination / _filename(metadata, suffix, extension)
        try:
            with candidate.open("x", encoding="utf-8", newline="\n") as output_file:
                output_file.write(content)
        except FileExistsError:
            continue
        return candidate

    raise RuntimeError("保存先のファイル名を決定できません。")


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
