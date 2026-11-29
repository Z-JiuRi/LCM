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
class SelectionContext:
    window: int
    region: str
    trigger: str
    active: str
    cap_bits: int
    pair_cap_bits: int
    limit: int


class CandidatePolicy(Protocol):
    def shortlist(
        self, context: SelectionContext, candidates: tuple[Candidate, ...]
    ) -> tuple[str, ...]:
        """按验证优先级返回候选名称；空元组表示继续使用在役模型。"""
        ...
