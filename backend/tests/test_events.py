"""進み具合のイベントと、SIGINT による停止のテスト。"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from app.cli import (
    EXIT_FAILED,
    EXIT_NO_SPEECH,
    EXIT_SUCCESS,
    _TranscriptionProgress,
    build_note_parser,
    build_parser,
    build_record_parser,
    main,
    run_note,
    run_pipeline,
    run_record,
)
from app.events import emit
from app.llm import LlmError
from app.settings import settings
from test_cli import (
    FailingRecorder,
    FailingSttProvider,
    FakeAnalyzer,
    FakeMeetingRecorder,
    FakeSttProvider,
    FixedAnalyzer,
    SecondPartFailingSttProvider,
    SilentRecorder,
    SilentSttProvider,
)
from app.audio.split import AudioPart
from wav_fixtures import tone, write_float_wav


BACKEND_DIR = Path(__file__).resolve().parents[1]


def read_events(path: Path) -> list[dict]:
    """イベントファイルを読む。無ければ空。"""
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class EventTestCase(unittest.TestCase):
    """作業用の NOTES_DIR とイベントファイルを用意する。"""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.notes = self.root / "notes"
        self.events = self.root / "events.jsonl"
        environment = patch.dict(os.environ, {"LMN_EVENTS_PATH": str(self.events)})
        environment.start()
        self.addCleanup(environment.stop)

    def names(self) -> list[str]:
        return [event["event"] for event in read_events(self.events)]

    def record(self, *options: str, **keywords: object) -> int:
        keywords.setdefault("recorder", FakeMeetingRecorder())
        keywords.setdefault("stt_provider", FakeSttProvider())
        keywords.setdefault("analyzer", FakeAnalyzer())
        args = build_record_parser().parse_args(list(options))
        return run_record(args, notes_dir=self.notes, **keywords)


class EmitTest(EventTestCase):
    def test_writes_nothing_when_the_variable_is_not_set(self) -> None:
        del os.environ["LMN_EVENTS_PATH"]

        emit("summarizing")

        self.assertFalse(self.events.exists())

    def test_ignores_an_events_file_that_cannot_be_written(self) -> None:
        os.environ["LMN_EVENTS_PATH"] = str(self.root)

        self.assertEqual(self.record("--title=会議"), EXIT_SUCCESS)

    def test_makes_relative_paths_absolute(self) -> None:
        emit("note_saved", path=Path("notes/a.md"))

        self.assertTrue(os.path.isabs(read_events(self.events)[0]["path"]))


class RecordEventTest(EventTestCase):
    def test_reports_each_step_of_a_recording_in_order(self) -> None:
        self.assertEqual(self.record("--title=会議"), EXIT_SUCCESS)

        events = read_events(self.events)
        self.assertEqual(
            self.names(),
            [
                "started",
                "recording_stopped",
                "audio_saved",
                "transcribing",
                "transcript_saved",
                "summarizing",
                "note_saved",
            ],
        )
        self.assertEqual(events[0], {"event": "started", "kind": "record", "notes_dir": str(self.notes)})
        for event in events:
            if "path" in event:
                self.assertTrue(Path(event["path"]).is_file(), event)

    def test_reports_audio_and_transcript_again_when_they_are_renamed(self) -> None:
        self.record(analyzer=FixedAnalyzer(title="推定した会議", participants=[]))

        events = read_events(self.events)
        for name in ("audio_saved", "transcript_saved"):
            paths = [event["path"] for event in events if event["event"] == name]
            self.assertEqual(len(paths), 2)
            self.assertIn("推定した会議", paths[-1])
            self.assertTrue(Path(paths[-1]).is_file())

    def test_reports_a_recorder_failure_once(self) -> None:
        self.assertEqual(self.record(recorder=FailingRecorder()), EXIT_FAILED)

        self.assertEqual(self.names(), ["started", "recording_stopped", "failed"])
        self.assertIn("画面収録の許可", read_events(self.events)[-1]["message"])

    def test_reports_silence_once_as_no_speech(self) -> None:
        self.assertEqual(self.record(recorder=SilentRecorder()), EXIT_NO_SPEECH)

        self.assertEqual(self.names(), ["started", "recording_stopped", "no_speech"])

    def test_reports_an_empty_transcript_as_no_speech_without_commands(self) -> None:
        self.assertEqual(self.record(stt_provider=SilentSttProvider()), EXIT_NO_SPEECH)

        self.assertEqual(self.names()[-2:], ["transcribing", "no_speech"])
        self.assertNotIn("python -m", read_events(self.events)[-1]["message"])

    def test_reports_a_transcription_failure_once_without_commands(self) -> None:
        self.assertEqual(self.record(stt_provider=FailingSttProvider()), EXIT_FAILED)

        self.assertEqual(self.names()[-2:], ["transcribing", "failed"])
        self.assertEqual(self.names().count("failed"), 1)
        self.assertNotIn("python -m", read_events(self.events)[-1]["message"])

    def test_reports_the_partial_transcript_before_the_failure(self) -> None:
        def split(path: Path, *, parts_dir: Path, on_status: object) -> list[AudioPart]:
            parts = [parts_dir / "first.wav", parts_dir / "second.wav"]
            for part in parts:
                write_float_wav(part, tone())
            return [AudioPart(path=part, start_seconds=index * 10.0) for index, part in enumerate(parts)]

        with patch("app.cli.split_for_transcription", split), patch(
            "app.cli.compress_for_transcription", lambda path, **_: path
        ):
            self.record(stt_provider=SecondPartFailingSttProvider())

        self.assertEqual(self.names()[-2:], ["transcript_saved", "failed"])


class FileAndNoteEventTest(EventTestCase):
    def test_reports_each_step_for_an_audio_file(self) -> None:
        audio = self.root / "a.wav"
        write_float_wav(audio, tone())

        run_pipeline(
            build_parser().parse_args([str(audio), "--title=会議"]),
            stt_provider=FakeSttProvider(),
            analyzer=FakeAnalyzer(),
            notes_dir=self.notes,
        )

        self.assertEqual(
            self.names(), ["started", "transcribing", "transcript_saved", "summarizing", "note_saved"]
        )
        self.assertEqual(read_events(self.events)[0]["kind"], "audio")

    def test_reports_each_step_for_a_saved_transcript(self) -> None:
        transcript = self.root / "a.txt"
        transcript.write_text("確認しました。", encoding="utf-8")

        run_note(
            build_note_parser().parse_args([str(transcript), "--title=会議"]),
            analyzer=FakeAnalyzer(),
            notes_dir=self.notes,
        )

        self.assertEqual(self.names(), ["started", "summarizing", "note_saved"])
        self.assertEqual(read_events(self.events)[0]["kind"], "note")

    def test_reports_an_error_from_the_command_once(self) -> None:
        with patch("app.cli.run_record", side_effect=LlmError("要約できません")):
            self.assertEqual(main(["record"]), EXIT_FAILED)

        self.assertEqual(read_events(self.events), [{"event": "failed", "message": "要約できません"}])

    def test_returns_130_without_a_failure_when_interrupted_while_summarizing(self) -> None:
        class InterruptingAnalyzer:
            def analyze(self, transcript: str) -> None:
                raise KeyboardInterrupt

        transcript = self.root / "a.txt"
        transcript.write_text("確認しました。", encoding="utf-8")

        with patch("app.cli.create_default_analyzer", InterruptingAnalyzer):
            self.assertEqual(main(["note", str(transcript)]), 130)

        self.assertEqual(self.names(), ["started", "summarizing"])

    def test_reports_a_silent_file_as_no_speech_once(self) -> None:
        audio = self.root / "silent.wav"
        write_float_wav(audio, [0.0] * 48_000)
        configured = replace(settings, openai_api_key="test", notes_dir=self.notes)

        with patch("app.cli.settings", configured), patch("app.cli.create_default_analyzer"):
            self.assertEqual(main([str(audio)]), EXIT_NO_SPEECH)

        self.assertEqual(self.names(), ["started", "no_speech"])

    def test_reports_transcription_progress_as_an_integer(self) -> None:
        progress = _TranscriptionProgress([100.0], lambda message: None)

        progress.tracker(0)(50.0)

        self.assertEqual(read_events(self.events), [{"event": "progress", "percent": 50}])


#: 子プロセスで CLI を動かす。録音ヘルパーと STT は差し替え、準備ができたら READY を出す。
DRIVER = """
import signal, sys, time
from pathlib import Path
signal.signal(signal.SIGINT, signal.default_int_handler)
from app import cli
from app.audio.macos import MacOsAudioRecorder
from app.audio.split import AudioPart
from app.stt import Segment

scenario, helper = sys.argv[1], Path(sys.argv[2])

def build(self):
    if scenario == "building":
        print("READY", flush=True)
        time.sleep(60)
    return helper

class Provider:
    def transcribe(self, path, *, on_progress=None):
        if scenario == "transcribing" and path.name == "second.wav":
            time.sleep(1)
            print("READY", flush=True)
            time.sleep(60)
        return [Segment(speaker="A", start=0.0, end=1.0, text="確認しました。")]

def split(path, *, parts_dir, on_status):
    parts = [parts_dir / "first.wav", parts_dir / "second.wav"]
    for part in parts:
        part.write_bytes(path.read_bytes())
    return [AudioPart(path=part, start_seconds=0.0) for part in parts]

MacOsAudioRecorder._build_binary = build
cli.OpenAiSttProvider = Provider
cli.split_for_transcription = split
cli.compress_for_transcription = lambda path, **_: path
sys.argv = ["app", "record", "--transcribe-only"]
cli.run()
"""

#: 録音ヘルパーの代わり。SIGINT を受けると正常終了する。
HELPER = """#!{python}
import shutil, signal, sys, time
signal.signal(signal.SIGINT, lambda *_: sys.exit(0))
mode, sample = {mode!r}, {sample!r}
if mode != "starting":
    shutil.copy(sample, sys.argv[2] + "/recording.wav")
if mode == "transcribing":
    sys.exit(0)
print("READY", flush=True)
time.sleep(60)
"""


@unittest.skipIf(sys.platform == "win32", "POSIX のシグナルを使う")
class InterruptTest(EventTestCase):
    def interrupt(self, scenario: str) -> tuple[int, str]:
        """子プロセスの python だけへ SIGINT を送り、終了コードと出力を返す。"""
        sample = self.root / "sample.wav"
        write_float_wav(sample, tone())
        helper = self.root / "helper"
        helper.write_text(
            HELPER.format(python=sys.executable, mode=scenario, sample=str(sample)), encoding="utf-8"
        )
        helper.chmod(0o755)
        environment = {
            **os.environ,
            "NOTES_DIR": str(self.notes),
            "OPENAI_API_KEY": "test",
            "PYTHONUNBUFFERED": "1",
            "PYTHONPATH": str(BACKEND_DIR),
        }
        process = subprocess.Popen(
            [sys.executable, "-c", DRIVER, scenario, str(helper)],
            cwd=BACKEND_DIR,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.addCleanup(process.kill)
        output = []
        for line in process.stdout:
            output.append(line)
            if line.strip() == "READY":
                break
        process.send_signal(signal.SIGINT)
        rest, _ = process.communicate(timeout=20)
        return process.returncode, "".join(output) + rest

    def assert_quietly_cancelled(self, scenario: str) -> None:
        code, output = self.interrupt(scenario)

        self.assertEqual(code, 130, output)
        self.assertNotIn("Traceback", output)
        self.assertEqual(self.names(), ["started"])
        self.assertEqual([path for path in self.notes.rglob("*") if path.is_file()], [])

    def test_exits_130_quietly_while_the_helper_is_being_built(self) -> None:
        self.assert_quietly_cancelled("building")

    def test_exits_130_quietly_while_the_helper_is_starting(self) -> None:
        self.assert_quietly_cancelled("starting")

    def test_stops_recording_and_continues_to_transcription(self) -> None:
        code, output = self.interrupt("recording")

        self.assertEqual(code, 0, output)
        self.assertNotIn("Traceback", output)
        self.assertEqual(self.names()[:3], ["started", "recording_stopped", "audio_saved"])
        self.assertEqual(self.names()[-1], "transcript_saved")

    def test_exits_130_keeping_the_recording_and_partial_transcript_while_transcribing(self) -> None:
        code, output = self.interrupt("transcribing")

        self.assertEqual(code, 130, output)
        self.assertNotIn("Traceback", output)
        self.assertEqual(self.names()[-1], "transcript_saved")
        self.assertNotIn("failed", self.names())
        for event in read_events(self.events):
            if "path" in event:
                self.assertTrue(Path(event["path"]).is_file(), event)


if __name__ == "__main__":
    unittest.main()
