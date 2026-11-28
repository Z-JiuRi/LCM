"""策略能看到的公共状态：阶段枚举、合法转移表、证据记录 Evidence、PublicState。

写入方只有 engine/ledger.py 的 Runtime；策略拿到的是深拷贝，改了也不影响账本。
PublicState.to_dict() 给出纯 JSON 结构，以后可以直接作为 LLM 的观测输入。
"""

from dataclasses import asdict, dataclass, field
from enum import Enum

from .types import ManagerError


class Phase(str, Enum):
    """管理阶段。

    OBSERVE：正常服务 / 取证 / 训练 / 验证；AWAIT_POSTCHECK：已上线，等下一窗口检查；
    POSTCHECKED：上线后检查已完成；DONE：已回退，本轮不再更新。
    """

    OBSERVE = 'observe'
    AWAIT_POSTCHECK = 'await_postcheck'
    POSTCHECKED = 'postchecked'
    DONE = 'done'


PHASE_TRANSITIONS = {
    Phase.OBSERVE: {Phase.AWAIT_POSTCHECK},
    Phase.AWAIT_POSTCHECK: {Phase.POSTCHECKED, Phase.DONE},
    Phase.POSTCHECKED: {Phase.DONE},
    Phase.DONE: set(),
}


def check_transition(current, new):
    """检查阶段转移是否合法，合法时返回新阶段；非法转移抛 invalid_input。"""
    if Phase(new) not in PHASE_TRANSITIONS[Phase(current)]:
        raise ManagerError('invalid_input', f'Illegal phase transition {current} -> {new}')
    return Phase(new)


@dataclass
class Evidence:
    """本轮已获得的公共证据摘要（不含数组、准确 H、事件标记或私有评分）。"""

    monitor: dict | None = None
    train_id: str | None = None
    audit_id: str | None = None
    audit: dict | None = None
    repair_done: bool = False
    fit_failed: bool = False
    candidate: dict | None = None
    candidate_attempt: int = 0
    validated_candidates: list = field(default_factory=list)
    validation: dict | None = None
    postcheck: dict | None = None
    activated_window: int | None = None
    last_tool: dict | None = None
    finish_reason: str | None = None


@dataclass(frozen=True)
class PublicState:
    """策略每次决策时看到的完整公共状态快照。"""

    active_id: str
    parent_id: str
    window: int
    alarm: bool
    phase: Phase
    remaining: dict
    evidence: Evidence
    stopped: bool = False

    def to_dict(self):
        """转成纯 JSON 字典（阶段写成字符串）。"""
        data = asdict(self)
        data['phase'] = Phase(self.phase).value
        return data
