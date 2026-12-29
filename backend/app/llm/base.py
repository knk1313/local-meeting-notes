"""会議の要約・タスク抽出で共通に使うデータ構造。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field


class LlmError(RuntimeError):
    """LLMによる会議分析に失敗したことを表す例外。"""


class LlmConnectionError(LlmError):
    """通信が切れた、提供元のサーバーがエラーを返した、またはレート制限に達したため会議分析に失敗したことを表す例外。

    PCのスリープや提供元の混雑などで起き、時間をおいて送り直せば回復しうる。
    キーの誤りや残高不足のように、待っても回復しない失敗とは区別する。
    """


@dataclass(frozen=True)
class Task:
    """会議から抽出した実行タスク。"""

    title: str
    assignee: str | None
    due_date: str | None


@dataclass(frozen=True)
class MeetingAnalysis:
    """会議の要約と、そこから抽出した情報。"""

    summary: list[str]
    decisions: list[str]
    open_questions: list[str]
    tasks: list[Task]
    #: 内容から推定した会議名。判断できない場合はNone。会議名の指定が無いときに使う。
    title: str | None = None
    #: 発言から根拠をもって分かった参加者名。参加者の指定が無いときに使う。
    participants: list[str] = field(default_factory=list)


class MeetingAnalyzer(ABC):
    """文字起こしを会議分析結果へ変換するインターフェース。"""

    @abstractmethod
    def analyze(self, transcript: str) -> MeetingAnalysis:
        """文字起こし全文を分析し、構造化した会議情報を返す。"""
