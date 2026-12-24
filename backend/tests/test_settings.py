"""環境変数（.env）から設定を読む処理のテスト。"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest.mock import patch

from app.settings import PROJECT_ROOT, Settings


def settings_with(**variables: str) -> Settings:
    """渡した環境変数だけがある状態で設定を読む。"""
    with patch.dict(os.environ, {"HOME": "/Users/someone", **variables}, clear=True):
        return Settings.from_environment()


class SettingsTest(unittest.TestCase):
    """保存先と録音の書き出し単位の読み方を確かめる。"""

    def test_notes_dir_starting_with_tilde_is_under_home(self) -> None:
        """~ で始まる保存先は、リポジトリの中の「~」ではなくホームの下にする。"""
        self.assertEqual(settings_with(NOTES_DIR="~/Documents/notes").notes_dir, Path("/Users/someone/Documents/notes"))

    def test_empty_values_mean_defaults(self) -> None:
        """「NOTES_DIR=」のように値を空にした行は、書いていないのと同じに扱う。"""
        settings = settings_with(NOTES_DIR="", RECORDING_BLOCK_SECONDS="")

        self.assertEqual(settings.notes_dir, PROJECT_ROOT / "notes")
        self.assertEqual(settings.recording_block_seconds, 15)

    def test_relative_and_absolute_notes_dir(self) -> None:
        """相対パスはリポジトリの直下から数え、絶対パスはそのまま使う。"""
        self.assertEqual(settings_with(NOTES_DIR="my-notes").notes_dir, PROJECT_ROOT / "my-notes")
        self.assertEqual(settings_with(NOTES_DIR="/Volumes/data/notes").notes_dir, Path("/Volumes/data/notes"))


if __name__ == "__main__":
    unittest.main()
