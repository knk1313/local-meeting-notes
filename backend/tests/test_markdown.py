"""会議ノートのMarkdown生成のユニットテスト。"""

from __future__ import annotations

import unittest
from datetime import date

from app.llm import MeetingAnalysis, Task
import tempfile
from pathlib import Path

from app.output.markdown import (
    MeetingFiles,
    MeetingMetadata,
    align_meeting_files,
    files_for_transcript,
    render_meeting_note,
    reserve_meeting_files,
    write_meeting_note,
    write_transcript,
)


class RenderMeetingNoteTest(unittest.TestCase):
    """テンプレートへの差し込みを検証する。"""

    def _render(self, analysis: MeetingAnalysis, title: str = "定例MTG") -> str:
        return render_meeting_note(
            MeetingMetadata(title=title, date=date(2026, 9, 28)),
            analysis,
        )

    def test_writes_each_section(self) -> None:
        """要約・決定事項・タスクをそれぞれの位置へ差し込み、文字起こしの欄は作らない。"""
        note = self._render(
            MeetingAnalysis(
                summary=["範囲を確認した。"],
                decisions=["仕様書を作る。"],
                open_questions=["担当は未定。"],
                tasks=[Task(title="仕様書を作成する", assignee="田中", due_date="次回")],
            )
        )

        self.assertIn('title: "定例MTG"', note)
        self.assertIn("- 範囲を確認した。", note)
        self.assertIn("- [ ] 仕様書を作成する（担当: 田中、期限: 次回）", note)
        self.assertNotIn("## 文字起こし", note)

    def test_does_not_expand_placeholders_inside_values(self) -> None:
        """差し込んだ文字列の中のプレースホルダは展開しない。"""
        note = self._render(
            MeetingAnalysis(
                summary=["{{decisions}} の扱いについて話した。"],
                decisions=["仕様書を作る。"],
                open_questions=[],
                tasks=[],
            )
        )

        summary_section = note.split("### 決定事項")[0]
        self.assertIn("{{decisions}} の扱いについて話した。", summary_section)
        self.assertNotIn("仕様書を作る。", summary_section)


class WriteTranscriptTest(unittest.TestCase):
    """文字起こしだけの保存を検証する。"""

    def test_writes_transcript_without_overwriting(self) -> None:
        """会議ノートと同じ命名で保存し、同名があれば連番を付ける。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory)
            metadata = MeetingMetadata(title="定例MTG", date=date(2026, 10, 13))

            first = write_transcript(metadata, "[A] 0.00s–1.00s: 一回目", notes_dir=notes_dir)
            second = write_transcript(metadata, "[A] 0.00s–1.00s: 二回目", notes_dir=notes_dir)

            self.assertEqual(first.parent, notes_dir / "transcripts" / "2026-10")
            self.assertEqual(first.name, "2026-10-13-定例MTG.transcript.txt")
            self.assertEqual(second.name, "2026-10-13-定例MTG-2.transcript.txt")
            self.assertEqual(first.read_text(encoding="utf-8"), "[A] 0.00s–1.00s: 一回目\n")



class OutputLayoutTest(unittest.TestCase):
    """要約と文字起こしを分け、会議の月ごとのディレクトリへ置くことを検証する。"""

    def test_separates_summaries_and_transcripts_by_meeting_month(self) -> None:
        """要約は summaries/、文字起こしは transcripts/ の、会議の月のディレクトリへ置く。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory)
            analysis = MeetingAnalysis(summary=["確認した。"], decisions=[], open_questions=[], tasks=[])

            september = write_meeting_note(
                MeetingMetadata(title="定例MTG", date=date(2026, 9, 30)), analysis, notes_dir=notes_dir
            )
            december = write_meeting_note(
                MeetingMetadata(title="定例MTG", date=date(2026, 12, 1)), analysis, notes_dir=notes_dir
            )
            transcript = write_transcript(
                MeetingMetadata(title="定例MTG", date=date(2026, 9, 30)), "[A] 0.00s–1.00s: 発言", notes_dir=notes_dir
            )

            self.assertEqual(september, notes_dir / "summaries" / "2026-09" / "2026-09-30-定例MTG.md")
            self.assertEqual(december, notes_dir / "summaries" / "2026-12" / "2026-12-01-定例MTG.md")
            self.assertEqual(transcript, notes_dir / "transcripts" / "2026-09" / "2026-09-30-定例MTG.transcript.txt")
            # 同じ日・同じ会議名でも、種類が違えば連番は付かない。
            self.assertEqual(sorted(path.name for path in notes_dir.iterdir()), ["summaries", "transcripts"])


class MeetingFilesTest(unittest.TestCase):
    """要約・文字起こし・録音を同じ名前でそろえることを検証する。"""

    def test_reserves_same_name_in_three_kinds(self) -> None:
        """3つの保存先は、種類ごとの月のディレクトリにあり、拡張子だけが違う。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory)

            files = reserve_meeting_files(MeetingMetadata(title="定例", date=date(2026, 10, 7)), notes_dir=notes_dir)

            self.assertEqual(
                files,
                MeetingFiles(
                    summary=notes_dir / "summaries" / "2026-10" / "2026-10-07-定例.md",
                    transcript=notes_dir / "transcripts" / "2026-10" / "2026-10-07-定例.transcript.txt",
                    audio=notes_dir / "audio" / "2026-10" / "2026-10-07-定例.wav",
                ),
            )
            # 名前を決めるだけで、ファイルは作らない。
            self.assertFalse(any(path.is_file() for path in notes_dir.rglob("*")))

    def test_adds_serial_when_any_kind_is_taken(self) -> None:
        """どれか1つでも同じ名前があれば、3つとも同じ連番を付ける。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory)
            metadata = MeetingMetadata(title="定例", date=date(2026, 10, 7))
            taken = notes_dir / "audio" / "2026-10" / "2026-10-07-定例.wav"
            taken.parent.mkdir(parents=True)
            taken.write_bytes(b"")

            files = reserve_meeting_files(metadata, notes_dir=notes_dir)

            self.assertEqual(files.summary.name, "2026-10-07-定例-2.md")
            self.assertEqual(files.transcript.name, "2026-10-07-定例-2.transcript.txt")
            self.assertEqual(files.audio.name, "2026-10-07-定例-2.wav")

    def test_creates_only_requested_kinds(self) -> None:
        """種類を絞ったときは、その種類の月のディレクトリだけを作る。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory)

            reserve_meeting_files(
                MeetingMetadata(title="定例", date=date(2026, 10, 7)), notes_dir=notes_dir, kinds=("transcripts",)
            )

            self.assertEqual([path.name for path in notes_dir.iterdir()], ["transcripts"])

    def test_align_moves_transcript_and_audio_to_new_title(self) -> None:
        """会議名が決まったら、保存済みの文字起こしと録音をその名前へ移す。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory)
            files = reserve_meeting_files(MeetingMetadata(title="仮", date=date(2026, 10, 7)), notes_dir=notes_dir)
            files.transcript.write_text("発言\n", encoding="utf-8")
            files.audio.write_bytes(b"RIFF")

            aligned = align_meeting_files(
                files, MeetingMetadata(title="採用面談", date=date(2026, 10, 7)), notes_dir=notes_dir
            )

            self.assertEqual(aligned.transcript.name, "2026-10-07-採用面談.transcript.txt")
            self.assertEqual(aligned.audio.name, "2026-10-07-採用面談.wav")
            self.assertEqual(aligned.summary.name, "2026-10-07-採用面談.md")
            self.assertEqual(aligned.transcript.read_text(encoding="utf-8"), "発言\n")
            self.assertFalse(files.transcript.exists())
            self.assertFalse(files.audio.exists())

    def test_align_keeps_files_whose_name_already_matches(self) -> None:
        """連番付きでも会議名どおりの名前なら、移さずにそのまま使う。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory)
            metadata = MeetingMetadata(title="定例", date=date(2026, 10, 7))
            reserve_meeting_files(metadata, notes_dir=notes_dir).transcript.write_text("前回\n", encoding="utf-8")
            files = reserve_meeting_files(metadata, notes_dir=notes_dir)
            files.transcript.write_text("今回\n", encoding="utf-8")

            self.assertEqual(align_meeting_files(files, metadata, notes_dir=notes_dir), files)
            self.assertEqual(files.transcript.name, "2026-10-07-定例-2.transcript.txt")

    def test_finds_summary_and_audio_for_saved_transcript(self) -> None:
        """NOTES_DIR/transcripts の文字起こしなら、同じ名前の要約と録音の保存先を返し、外なら返さない。"""
        with tempfile.TemporaryDirectory() as temporary_directory:
            notes_dir = Path(temporary_directory)
            transcript = notes_dir / "transcripts" / "2026-10" / "2026-10-07-定例.transcript.txt"

            files = files_for_transcript(transcript, notes_dir=notes_dir)

            self.assertIsNotNone(files)
            assert files is not None
            self.assertEqual(files.summary, notes_dir / "summaries" / "2026-10" / "2026-10-07-定例.md")
            self.assertEqual(files.audio, notes_dir / "audio" / "2026-10" / "2026-10-07-定例.wav")
            self.assertIsNone(files_for_transcript(notes_dir / "2026-10-07-定例.transcript.txt", notes_dir=notes_dir))


if __name__ == "__main__":
    unittest.main()
