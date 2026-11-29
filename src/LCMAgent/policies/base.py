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
class Observation:
    """已结算窗口的公开摘要，不持有回放器或原始 CSI 的引用。"""

    window: int
    region: str
    active: str | None
    peer: str | None
    purpose: str
    decision: str
    users: int
    gain_low: float | None
    gain_high: float | None
    spatial_blocks: int | None
    service_quality: float | None
    service_bits: int
    shadow_bits: int


class PolicyUnavailable(Exception):
    """适配器以固定原因码通知会话保持当前服务。"""

    def __init__(self, reason):
        if reason not in {"policy_error", "invalid_proposal", "trace_miss", "policy_timeout"}:
            raise ValueError("unknown policy failure")
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class SelectionContext:
    window: int
    region: str
    trigger: str
    active: str
    cap_bits: int
    pair_cap_bits: int
    limit: int
    remaining_probes: int | None = None
    history: tuple[Observation, ...] = ()
    attempt: int = 1
    attempt_limit: int = 2


class CandidatePolicy(Protocol):
    def shortlist(
        self, context: SelectionContext, candidates: tuple[Candidate, ...]
    ) -> tuple[str, ...]:
        """按验证优先级返回候选名称；空元组表示继续使用在役模型。"""
        ...
