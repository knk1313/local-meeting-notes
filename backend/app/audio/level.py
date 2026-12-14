"""録音音声の音量を測る処理。発話が無い録音をSTTへ送らないために使う。"""

from __future__ import annotations

import operator
from pathlib import Path
from typing import BinaryIO

from app.audio.wav import WavInfo, read_info, read_samples


#: これを下回る実効値(RMS)の音声は、発話が含まれていないとみなす。
#: 実測では通常の会話が 0.012〜0.047、キャプチャ停止後の無音が 0.0000〜0.0002 だった。
SILENCE_RMS_THRESHOLD = 0.0005

#: 録音全体をこの大きさの区間に分けて順に測る(float32 モノラル48kHzで約0.34秒)。
#: 全体の平均だけで決めると、長い録音の一部にしかない短い発話が埋もれるため、区間ごとに測る。
BLOCK_BYTES = 64 * 1024


def is_silent(path: Path, threshold: float = SILENCE_RMS_THRESHOLD) -> bool:
    """音声に発話が含まれていないとみなせるかを返す。

    録音全体を走査し、どの区間も閾値を下回るときだけTrueを返す。無音と判定した録音は
    削除されることがあるため、判定できない場合や読み取りに失敗した場合はFalseを返す。
    """
    level = _loudest_block_rms(path, stop_at=threshold)
    return level is not None and level < threshold


def rms_level(path: Path) -> float | None:
    """録音全体を区間ごとに測り、最も大きい区間の実効値(RMS)を0.0〜1.0で返す。

    読み取れない形式ならNoneを返す。
    """
    return _loudest_block_rms(path, stop_at=None)


def _loudest_block_rms(path: Path, stop_at: float | None) -> float | None:
    """区間ごとの実効値の最大を返す。stop_at 以上の区間が見つかった時点で走査をやめる。"""
    info = read_info(path)
    if info is None or info.sample_type is None or info.data_size <= 0:
        return None

    typecode, scale = info.sample_type
    try:
        with path.open("rb") as audio:
            return _scan_blocks(audio, info, typecode, scale, stop_at)
    except OSError:
        return None


def _scan_blocks(
    audio: BinaryIO, info: WavInfo, typecode: str, scale: float, stop_at: float | None
) -> float | None:
    """data部を先頭から末尾まで区間ごとに読み、実効値の最大を返す。"""
    # 区間の大きさをフレーム境界へ揃える。途中のバイトから読むと、
    # サンプルの並びがずれて値が意味を失うため。
    frame = info.bytes_per_frame
    block = max(frame, BLOCK_BYTES // frame * frame)
    loudest: float | None = None

    audio.seek(info.data_offset)
    remaining = info.data_size
    while remaining > 0:
        samples = read_samples(audio, typecode, min(block, remaining))
        if not samples:
            break
        remaining -= len(samples) * samples.itemsize
        level = (sum(map(operator.mul, samples, samples)) / len(samples)) ** 0.5 * scale
        if loudest is None or level > loudest:
            loudest = level
        if stop_at is not None and loudest >= stop_at:
            break

    return loudest
