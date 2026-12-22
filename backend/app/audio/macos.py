"""macOS標準Frameworkを使う録音ヘルパーの起動処理。"""

from __future__ import annotations

import shutil
import signal
import subprocess
import sys
import time
from collections import deque
from contextlib import contextmanager
from threading import Lock, Thread, current_thread, main_thread
from pathlib import Path
from typing import Iterator

from app.audio.base import AudioCaptureError, AudioRecorder
from app.settings import PROJECT_ROOT


SWIFT_SOURCE_PATH = Path(__file__).resolve().parent / "native" / "macos_recorder.swift"
BUILD_DIR = PROJECT_ROOT / "backend" / ".build"
BINARY_PATH = BUILD_DIR / "macos-recorder"
MINIMUM_BLOCK_SECONDS = 5
MAXIMUM_BLOCK_SECONDS = 60

# 失敗理由として保持する、録音ヘルパーのstderr末尾の行数。
RETAINED_ERROR_LINES = 5

# 録音は続いている旨の注意書きにつく接頭辞。失敗理由としては扱わない。
WARNING_PREFIX = "警告:"

# 停止シグナルを送り直す間隔（秒）と回数。起動直後は取りこぼされることがある。
STOP_RETRY_SECONDS = 1.0
STOP_RETRY_LIMIT = 5

# 送り直しても止まらないときに強制終了へ切り替えたあと、終了を待つ時間（秒）。
# SIGTERM で終わらなければ SIGKILL を送る。待ち続けるとCLIが止まったままになるため。
FORCE_STOP_TIMEOUT_SECONDS = 2.0

# macOSが録音ヘルパーを強制終了したときの理由。stderrに何も出ないため、こちらで補う。
# 起動元のターミナルアプリのInfo.plistにマイクの使用目的(NSMicrophoneUsageDescription)が
# 無いと、macOSは許可ダイアログを出さずにSIGABRTで終了させる。
# 詳細は ~/Library/Logs/DiagnosticReports/macos-recorder-*.ips に記録される。
PRIVACY_ABORT_REASON = (
    "macOSに強制終了されました。このターミナルはマイクの許可を求められません。"
    "Terminal.app などから実行してください。"
)


class MacOsAudioRecorder(AudioRecorder):
    """macOSのシステム音声と既定マイクを録音するプロバイダ。"""

    def __init__(self) -> None:
        self._process: subprocess.Popen[bytes] | None = None
        self._stop_requested = False
        self._process_lock = Lock()
        self._error_lines: deque[str] = deque(maxlen=RETAINED_ERROR_LINES)
        self._error_reader: Thread | None = None
        self._interrupted = False

    @property
    def interrupted(self) -> bool:
        """録音中や準備中に、利用者の停止操作（SIGINT）を受けたか。"""
        return self._interrupted

    @property
    def last_error(self) -> str | None:
        """録音ヘルパーがstderrへ出力した直近の内容を返す。"""
        return "\n".join(self._error_lines) or None

    def record(self, output_dir: Path, block_seconds: int) -> int:
        """ネイティブ録音ヘルパーを起動し、停止されるまで待機する。"""
        self._interrupted = False
        process: subprocess.Popen[bytes] | None = None
        try:
            process = self.start(output_dir, block_seconds)
            exit_code = process.wait()
        except KeyboardInterrupt:
            self._interrupted = True
            # 起動の途中で届いた場合も、起動済みのヘルパーは止めてから戻る。
            process = self._process
            if process is None:
                raise
            self.request_stop()
            exit_code = process.wait()
        finally:
            if self._error_reader is not None:
                self._error_reader.join(timeout=2)
            if process is not None:
                self._clear_process(process)
        # シグナルで落ちたときはstderrに理由が出ないため、終了の仕方から理由を補う。
        if not self._error_lines:
            reason = _signal_reason(exit_code)
            if reason is not None:
                self._error_lines.append(reason)
        return exit_code

    def start(self, output_dir: Path, block_seconds: int) -> subprocess.Popen[bytes]:
        """録音ヘルパーを非同期で起動し、停止用のプロセスを返す。"""
        _validate_block_seconds(block_seconds)
        binary_path = self._build_binary()
        output_dir.mkdir(parents=True, exist_ok=True)

        with _deferred_interrupt(), self._process_lock:
            if self._process is not None and self._process.poll() is None:
                raise AudioCaptureError("すでに録音中です。")
            self._error_lines.clear()
            self._process = subprocess.Popen(
                [
                    str(binary_path),
                    "--output-dir",
                    str(output_dir),
                    "--block-seconds",
                    str(block_seconds),
                ],
                stderr=subprocess.PIPE,
            )
            # 権限拒否などの失敗理由をstderrから拾い、呼び出し元へ伝える。
            self._error_reader = Thread(
                target=self._read_errors, args=(self._process,), name="recorder-stderr", daemon=True
            )
            self._error_reader.start()
            if self._stop_requested:
                self._process.send_signal(signal.SIGINT)
            return self._process

    def _read_errors(self, process: subprocess.Popen[bytes]) -> None:
        """ヘルパーのstderrを端末へ流しつつ、失敗理由として保持する。"""
        if process.stderr is None:
            return
        for line in process.stderr:
            message = line.decode("utf-8", errors="replace").rstrip()
            if not message:
                continue
            print(message, file=sys.stderr)
            # 注意書きは失敗理由ではないため、last_error には残さない。
            if not message.startswith(WARNING_PREFIX):
                self._error_lines.append(message)

    def request_stop(self) -> None:
        """録音ヘルパーへ停止シグナルを送る。完了処理は呼び出し元で待機する。"""
        with self._process_lock:
            self._stop_requested = True
            process = self._process
        if process is None or process.poll() is not None:
            return

        self._send_stop(process)
        # 起動直後はシグナルを受け取れないことがあるため、終了するまで送り直す。
        Thread(target=self._resend_stop, args=(process,), name="recorder-stop", daemon=True).start()

    def _resend_stop(self, process: subprocess.Popen[bytes]) -> None:
        """停止シグナルが効くまで、間隔をあけて送り直す。それでも止まらなければ強制終了する。"""
        for _ in range(STOP_RETRY_LIMIT):
            time.sleep(STOP_RETRY_SECONDS)
            if process.poll() is not None:
                return
            self._send_stop(process)
        time.sleep(STOP_RETRY_SECONDS)
        if process.poll() is None:
            self._force_stop(process)

    def _force_stop(self, process: subprocess.Popen[bytes]) -> None:
        """停止シグナルに応じないヘルパーを強制終了し、親の ``wait()`` が返るようにする。"""
        print("警告: 録音ヘルパーが停止に応じないため、強制終了します。", file=sys.stderr)
        try:
            process.terminate()
            try:
                process.wait(timeout=FORCE_STOP_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
        except (OSError, ValueError):
            return

    def _send_stop(self, process: subprocess.Popen[bytes]) -> None:
        """停止シグナルを送る。すでに終了していれば何もしない。"""
        try:
            process.send_signal(signal.SIGINT)
        except (OSError, ValueError):
            return

    def _clear_process(self, process: subprocess.Popen[bytes]) -> None:
        with self._process_lock:
            if self._process is process:
                self._process = None

    def _build_binary(self) -> Path:
        """Swiftソースに変更がある場合だけ、録音ヘルパーをビルドする。"""
        swiftc = shutil.which("swiftc")
        if swiftc is None:
            raise AudioCaptureError(
                "Swiftコンパイラが見つかりません。Xcode Command Line Toolsをインストールしてください。"
            )
        if not SWIFT_SOURCE_PATH.is_file():
            raise AudioCaptureError(f"macOS録音ヘルパーが見つかりません: {SWIFT_SOURCE_PATH}")

        if BINARY_PATH.exists() and BINARY_PATH.stat().st_mtime >= SWIFT_SOURCE_PATH.stat().st_mtime:
            return BINARY_PATH

        BUILD_DIR.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.run(
                [
                    swiftc,
                    str(SWIFT_SOURCE_PATH),
                    "-framework",
                    "AVFoundation",
                    "-framework",
                    "ScreenCaptureKit",
                    "-o",
                    str(BINARY_PATH),
                ],
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            raise AudioCaptureError("macOS録音ヘルパーのビルドに失敗しました。") from exc
        return BINARY_PATH


@contextmanager
def _deferred_interrupt() -> Iterator[None]:
    """ブロックを抜けるまで SIGINT を保留する。

    ヘルパーの起動と記録の間で中断すると、止められない録音が残るため。
    """
    if current_thread() is not main_thread() or signal.getsignal(signal.SIGINT) is not signal.default_int_handler:
        yield
        return
    received: list[int] = []
    signal.signal(signal.SIGINT, lambda number, _frame: received.append(number))
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, signal.default_int_handler)
    if received:
        raise KeyboardInterrupt


def _signal_reason(exit_code: int) -> str | None:
    """シグナルで終了したときの失敗理由を返す。シグナルによる終了でなければNone。"""
    if exit_code >= 0:
        return None
    if exit_code == -signal.SIGABRT:
        return PRIVACY_ABORT_REASON
    try:
        name = signal.Signals(-exit_code).name
    except ValueError:
        name = f"シグナル{-exit_code}"
    return f"録音ヘルパーが{name}で異常終了しました。"


def _validate_block_seconds(block_seconds: int) -> None:
    """扱いやすい範囲のチャンク長か検証する。"""
    if MINIMUM_BLOCK_SECONDS <= block_seconds <= MAXIMUM_BLOCK_SECONDS:
        return
    raise AudioCaptureError(
        f"書き出し単位は{MINIMUM_BLOCK_SECONDS}〜{MAXIMUM_BLOCK_SECONDS}秒で指定してください: {block_seconds}"
    )
