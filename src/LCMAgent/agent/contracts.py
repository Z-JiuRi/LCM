"""Agent 运行时的不可变协议类型、异常与跨模块调用契约。"""

from dataclasses import dataclass, field
from typing import Any, Literal, Mapping, Protocol

Action = Literal["hold", "request_monitor", "request_probe"]
JsonObject = Mapping[str, Any]

MONITOR_TONES_STEP = 8
MONITOR_PILOT_SYMBOLS_PER_TONE = 4


def monitor_pilot_cost(row_count: int, nc: int = 64) -> int:
    """给定样本数计算单波束在役导频符号开销（默认每 8 频点 4 符号 = 32 * N）。"""
    tones = (nc + MONITOR_TONES_STEP - 1) // MONITOR_TONES_STEP
    return int(row_count) * tones * MONITOR_PILOT_SYMBOLS_PER_TONE


class ToolArgumentError(ValueError):
    """工具参数校验失败。"""


class ContextBudgetExceeded(RuntimeError):
    """必选硬状态与工具 schema 自身已超过模型可用上下文容量。"""

    status = "context_budget_exceeded"


class ModelDeadlineExceeded(RuntimeError):
    """模型调用或当前决策窗口墙钟时限耗尽。"""

    def __init__(self, status: str = "call_timeout", detail: str = ""):
        super().__init__(detail or status)
        self.status = status


@dataclass(frozen=True)
class BudgetConfig:
    model_tokens: int = 16384
    output_reserve: int = 1024
    safety_margin: int = 512
    max_model_calls: int = 4
    max_parallel_reads: int = 4
    max_tool_bytes: int = 4096
    call_timeout_ms: int = 30000
    window_deadline_ms: int = 60000
    tokenizer_version: str = "est_v1"
    monitor_pilot_budget: int | None = 4096


@dataclass(frozen=True)
class WindowKey:
    session_id: str
    window_id: int


@dataclass(frozen=True)
class DecisionKey(WindowKey):
    revision: int


@dataclass(frozen=True)
class Event:
    event_id: str
    seq: int
    thread_id: str
    kind: str
    payload: dict[str, Any] = field(default_factory=dict)
    window_key: DecisionKey | None = None


@dataclass(frozen=True)
class ScheduledWindow:
    """由 CLI 场景或 benchmark 公开计划生成的冻结窗口调度描述。"""

    key: WindowKey
    thread_id: str
    open_event_id: str
    settlement_id: str
    region_key: str
    cap_bits: int
    pair_cap_bits: int
    drop_ack: bool = False
    link_bad: bool = False
    delayed: bool = False
    allow_probe: bool = True
    allow_monitor: bool = True
    row_count: int = 16
    deadline_ms: int = 60000
    external_wake: tuple[str, ...] = ()

    @property
    def session_id(self) -> str:
        return self.key.session_id

    def monitor_ceiling(self) -> int:
        return monitor_pilot_cost(self.row_count)

    def decision_arguments(
        self,
        *,
        ack: Any = None,
        extra_wake: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        return dict(
            region=self.region_key,
            cap=self.cap_bits,
            pair_cap=self.pair_cap_bits,
            ack=ack,
            link_bad=self.link_bad,
            allow_probe=self.allow_probe,
            allow_monitor=self.allow_monitor,
            monitor_ceiling=self.monitor_ceiling(),
            deadline_ms=self.deadline_ms,
            external_wake=tuple(dict.fromkeys((*self.external_wake, *extra_wake))),
        )

    def decision_event(self, snapshot: "Snapshot") -> Event:
        return Event(
            event_id=f"decision:{self.open_event_id}:r{snapshot.key.revision}",
            seq=0,
            thread_id=self.thread_id,
            kind="decision_opened",
            payload={
                "window_id": snapshot.key.window_id,
                "region_key": snapshot.region_key,
                "revision": snapshot.key.revision,
                "wake_reasons": list(snapshot.wake_reasons),
                "allowed": sorted(snapshot.allowed),
            },
            window_key=snapshot.key,
        )


@dataclass(frozen=True)
class Snapshot:
    """Session.begin_decision 发布的只读决策机会快照。"""

    key: DecisionKey
    generation: int
    region_key: str
    active_name: str
    active_version: str
    active_card: dict[str, Any]
    cap_bits: int
    pair_cap_bits: int
    wake_reasons: tuple[str, ...]
    deadline_ms: int
    allowed: frozenset[Action]
    remaining_monitor_pilots: int | None
    remaining_probe_windows: int | None
    monitor_ceiling: int
    attempt: int
    attempt_limit: int
    candidates: tuple[dict[str, Any], ...]
    ack_expired_prepare_window: int | None = None
    context_rollback_prepare_window: int | None = None
    ack_sent: dict[str, Any] | None = None


@dataclass(frozen=True)
class WindowPlan:
    """窗口动作锁定后的执行计划，显式监测标志与操作 ID 独立于旧 Window 序列化结构。"""

    window: Any
    monitor_requested: bool
    operation_id: str | None
    revision: int = 0
    monitor_reserved_pilots: int = 0
    ack_expired_prepare_window: int | None = None
    context_rollback_prepare_window: int | None = None
    ack_sent: dict[str, Any] | None = None


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ModelReply:
    # "ok" | "call_timeout" | "transport_busy_timeout" | "invalid_proposal" | "policy_error"
    status: str
    assistant_message: dict[str, Any] = field(default_factory=dict)
    calls: tuple[ToolCall, ...] = ()
    usage: dict[str, int] = field(default_factory=dict)
    latency_ms: int = 0
    served_model: str | None = None
    error_detail: str | None = None


@dataclass(frozen=True)
class Intent:
    key: DecisionKey
    action: Action
    arguments: dict[str, Any]


@dataclass(frozen=True)
class Receipt:
    operation_id: str
    status: Literal["accepted", "rejected", "stale"]
    reason: str
    public: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MeasuredWindow:
    """物理测量后端向结算事务递交的观测结果（不含私有 D 或干净物理信道）。"""

    pair: Any
    users: int
    spatial_blocks: int | None
    monitor_quality: float | None
    costs: dict[str, int]
    radio_checkpoint: bytes
    nmse_linear: float | None = None


@dataclass(frozen=True)
class SettlementResult:
    settlement_id: str
    evidence_id: str
    key: WindowKey
    revision: int
    region_key: str
    purpose: str
    active: str | None
    active_version: str | None
    peer: str | None
    peer_version: str | None
    decision: str
    final_status: str
    confirmed_active: str | None
    ticket: dict[str, Any] | None
    public_record: dict[str, Any]
    public_event: Event
    invalidated_prepare_window: int | None = None
    confirmed_prepare_window: int | None = None


@dataclass(frozen=True)
class ToolInvocation:
    """统一传入全部工具处理器的可信只读调用上下文。"""

    thread_id: str
    snapshot: Snapshot
    store: Any
    skills: Any
    memory_snapshot: Any
    clock: Any
    step: int
    call_index: int
    call_id: str
    operation_id: str
    frequency_grid_sha256: str
    measurement_protocol_sha256: str
    replay_reads: Any = None
    max_skill_tokens: int = 800

    @property
    def call_key(self) -> tuple[str, int, int, str]:
        return (self.thread_id, self.snapshot.key.window_id, self.step, self.call_id)

    def permits(self, tool_name: str, kind: str) -> bool:
        if kind == "wireless":
            return tool_name in self.snapshot.allowed
        return True

    def lookup_snapshot_candidate(self, candidate_ref: str) -> dict[str, Any] | None:
        """在当前窗口快照内解析短引用 c1、模型名或版本哈希；不跨窗口复用。"""
        for card in self.snapshot.candidates:
            if candidate_ref in (card["ref"], card["name"], card["version"]):
                return card
        return None


class PrivateInput(Protocol):
    def measure(self, radio: Any, plan: WindowPlan, rules: Any) -> MeasuredWindow: ...

    def no_service_observation(self, plan: WindowPlan, radio: Any) -> MeasuredWindow: ...


class ModelClient(Protocol):
    def generate(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        timeout_ms: int,
        max_output_tokens: int,
    ) -> ModelReply: ...


class AdmissionClock(Protocol):
    def window_started(self, thread_id: str, window_id: int, *, opened_at: float) -> None: ...

    def remaining_ms(self, thread_id: str, window_id: int, deadline_ms: int, *, step: int) -> int: ...

    def recorded_admission_time(self, call_key: tuple[str, int, int, str]) -> int: ...
