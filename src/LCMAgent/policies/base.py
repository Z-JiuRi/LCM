"""候选策略的公开输入。策略只提议要验证的模型，执行层持有会话状态。"""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Candidate:
    name: str
    architecture: str
    mode: str
    quant_bits: int
    max_bits: int
    val_nmse_db: float


@dataclass(frozen=True)
class Outcome:
    """一次已结算的配对窗口：验证（新相对在役）或上线复核（新相对旧）的公开结论。"""

    window: int
    region: str
    purpose: str
    active: str
    peer: str
    decision: str
    users: int
    low: float | None
    high: float | None


@dataclass(frozen=True)
class SelectionContext:
    window: int
    region: str
    trigger: str
    active: str
    cap_bits: int
    pair_cap_bits: int
    limit: int
    history: tuple[Outcome, ...] = ()
    attempt: int = 1


class PolicyUnavailable(Exception):
    """策略暂时给不出提议（超时、端点故障、回复格式错误、录制缺失）；执行层继续在役服务。"""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class CandidatePolicy(Protocol):
    def shortlist(
        self, context: SelectionContext, candidates: tuple[Candidate, ...]
    ) -> tuple[str, ...]:
        """按验证优先级返回候选名称；空元组表示继续使用在役模型。"""
        ...
