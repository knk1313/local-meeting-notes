"""録音チャンクの音量判定のユニットテスト。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.audio.level import SILENCE_RMS_THRESHOLD, is_silent, rms_level
from wav_fixtures import silence, tone, write_float_wav


class LevelTest(unittest.TestCase):
    """無音チャンクをSTTへ送らないための判定を検証する。"""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self._temporary.name)
        self.addCleanup(self._temporary.cleanup)

    def test_detects_silence(self) -> None:
        """振幅ゼロのチャンクは無音と判定する。"""
        path = self.directory / "silent.wav"
        write_float_wav(path, silence())

        self.assertEqual(rms_level(path), 0.0)
        self.assertTrue(is_silent(path))

    def test_keeps_audible_audio(self) -> None:
        """発話相当の音量があるチャンクは無音と判定しない。"""
        path = self.directory / "tone.wav"
        write_float_wav(path, tone())

        level = rms_level(path)
        self.assertIsNotNone(level)
        self.assertGreater(level, SILENCE_RMS_THRESHOLD)
        self.assertFalse(is_silent(path))

    def test_measures_correctly_when_the_size_is_not_a_multiple_of_the_window(self) -> None:
        """データ長が窓の倍数でなくても、サンプル境界からずれずに測る。"""
        path = self.directory / "odd.wav"
        samples = tone(seconds=0.5)[:12_345]  # 窓の倍数にならない長さ
        write_float_wav(path, samples)
        expected = (sum(sample * sample for sample in samples) / len(samples)) ** 0.5

        level = rms_level(path)

        self.assertIsNotNone(level)
        self.assertAlmostEqual(level, expected, delta=0.01)

    def test_short_speech_in_a_long_recording_is_not_silence(self) -> None:
        """長い録音の一部にしか発話がなくても、全体を走査して無音と判定しない。

        録音全体の平均では閾値を下回る小さく短い発話を、末尾に置いて確かめる。
        """
        path = self.directory / "mostly-silent.wav"
        speech = tone(seconds=0.05, amplitude=0.02)
        samples = silence(seconds=60.0)
        samples[-len(speech):] = speech
        write_float_wav(path, samples)
        overall = (sum(sample * sample for sample in samples) / len(samples)) ** 0.5
        self.assertLess(overall, SILENCE_RMS_THRESHOLD)  # 平均だけで決めると消えてしまう録音

        self.assertFalse(is_silent(path))

    def test_long_silence_is_detected_to_the_end(self) -> None:
        """全体が無音の長い録音は、末尾まで測ったうえで無音と判定する。"""
        path = self.directory / "long-silent.wav"
        write_float_wav(path, silence(seconds=10.0))

        self.assertEqual(rms_level(path), 0.0)
        self.assertTrue(is_silent(path))

    def test_unknown_format_is_not_treated_as_silence(self) -> None:
        """読み取れないファイルは、取りこぼさないようSTTへ送る。"""
        path = self.directory / "broken.wav"
        path.write_bytes(b"not a wav file")

        self.assertIsNone(rms_level(path))
        self.assertFalse(is_silent(path))


if __name__ == "__main__":
    unittest.main()
