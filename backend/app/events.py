"""メニューバーアプリなど、CLIを呼び出す側へ進み具合を伝えるイベント。

環境変数 ``LMN_EVENTS_PATH`` があるときだけ、1行1JSONをそのファイルへ追記する。
"""

from __future__ import annotations

import json
import os
from pathlib import Path


EVENTS_PATH_VARIABLE = "LMN_EVENTS_PATH"


def emit(event: str, **values: object) -> None:
    """イベントを1行追記する。``Path`` の値は絶対パスにする。

    書けなくても録音や文字起こしは止めないため、失敗は無視する。
    """
    events_path = os.environ.get(EVENTS_PATH_VARIABLE)
    if not events_path:
        return
    try:
        record = {"event": event}
        for key, value in values.items():
            record[key] = os.path.abspath(value) if isinstance(value, Path) else value
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with open(events_path, "a", encoding="utf-8") as events_file:
            events_file.write(line)
    except (OSError, ValueError):
        return
