"""会議ノートのMarkdown生成のユニットテスト。"""

from __future__ import annotations

import unittest
from datetime import date

from app.llm import MeetingAnalysis, Task
import tempfile
from pathlib import Path

from app.output.markdown import MeetingMetadata, render_meeting_note, write_meeting_note, write_transcript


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


if __name__ == "__main__":
    unittest.main()
