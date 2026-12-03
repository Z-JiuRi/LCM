"""同一会话每窗口一个动作。控制器只接触模型卡、预算、ACK 和配对效用区间。"""

from collections import deque
from dataclasses import asdict, dataclass
from math import isfinite

from ..agent.contracts import (
    DecisionKey,
    Event,
    Intent,
    MeasuredWindow,
    Receipt,
    SettlementResult,
    Snapshot,
    WindowKey,
    WindowPlan,
)
from ..policies.base import (
    Candidate,
    CandidatePolicy,
    Observation,
    PolicyUnavailable,
    SelectionContext,
)
from ..policies.llm import fingerprint
from ..policies.rule import RulePolicy


@dataclass(frozen=True)
class Rules:
    shortlist: int = 2
    cooldown: int = 3
    bad_windows: int = 2
    min_users: int = 8
    min_blocks: int = 4
    block_m: float = 25.0
    gain: float = 0.02
    post_loss: float = 0.02
    quality_floor: float | None = None
    probe_windows: int | None = 8

    def __post_init__(self):
        if (
            any(
                type(v) is not int or v < 1
                for v in (
                    self.shortlist,
                    self.cooldown,
                    self.bad_windows,
                    self.min_users,
                    self.min_blocks,
                )
            )
            or min(self.min_users, self.min_blocks) < 2
            or not isfinite(self.block_m)
            or self.block_m <= 0
        ):
            raise ValueError("invalid window, shortlist or sample count")
        if self.probe_windows is not None and (
            type(self.probe_windows) is not int or self.probe_windows < 0
        ):
            raise ValueError("probe_windows must be a nonnegative integer")
        if self.quality_floor is not None and (
            not isfinite(self.quality_floor) or self.quality_floor < 0
        ):
            raise ValueError("quality_floor must be a finite nonnegative link utility")
        if any(not isfinite(v) or v < 0 for v in (self.gain, self.post_loss)):
            raise ValueError("gain and post_loss must be finite and nonnegative")


@dataclass(frozen=True)
class Ticket:
    number: int
    parent: str
    candidate: str
    parent_version: str
    candidate_version: str
    effective_window: int


@dataclass(frozen=True)
class Window:
    index: int
    region: str
    active: str | None
    generation: int
    peer: str | None
    purpose: str
    reason: str
    trigger: str


@dataclass(frozen=True)
class Evidence:
    window: Window
    users: int
    low: float | None
    high: float | None


class Session:
    """一个区域服务会话。安全档预装且已协商；所有变更只在报告窗口边界生效。"""

    def __init__(
        self,
        profiles,
        fallback,
        supported,
        rules=Rules(),
        *,
        policy: CandidatePolicy | None = None,
        adaptive=False,
        session_id: str = "session-1",
        monitor_pilot_budget: int | None = None,
    ):
        supported = frozenset(supported)
        if fallback not in supported or not supported <= profiles.keys():
            raise ValueError("unknown supported profile or missing fallback")
        if profiles[fallback].config.mode != "plain" or profiles[fallback].max_bits is None:
            raise ValueError("fallback must be a quantized plain pair")
        if (
            len({profiles[k].val_source for k in supported if profiles[k].max_bits is not None})
            != 1
        ):
            raise ValueError("candidate validation priors must use the same validation source")
        if monitor_pilot_budget is not None and (
            type(monitor_pilot_budget) is not int or monitor_pilot_budget < 0
        ):
            raise ValueError("monitor_pilot_budget must be a nonnegative integer")
        self.session_id = session_id
        self.profiles = profiles
        self.fallback = fallback
        self.supported = supported
        self.rules = rules
        self.monitor_pilot_budget = monitor_pilot_budget
        self.policy = RulePolicy() if policy is None else policy
        self.active = self.previous = self.pending = None
        self.region = self.limits = self.open_window = None
        self.open_snapshot: Snapshot | None = None
        self.closed_plan: WindowPlan | None = None
        self.adaptive = adaptive
        self.history = deque(maxlen=8)
        self.last_service_measurement = None
        self.tried = set()
        self.reconsider = False
        self.monitor_wakeup_pending = False
        self.queue = []
        self.spent_probes = 0
        self.reserved_probe_windows = 0
        self.spent_monitor_pilots = 0
        self.reserved_monitor_pilots = 0
        self.pending_prepare_window: int | None = None
        self.previous_prepare_window: int | None = None
        self.failed_pairs = set()
        self.index = self.generation = self.revision = self.serial = 0
        self.bad_count = self.resume_at = 0

    def _activate(self, name):
        if self.active != name:
            self.active = name
            self.generation += 1

    def _shortlist(self, feasible, context):
        remaining = context.pair_cap_bits - self.profiles[self.active].max_bits
        candidates = []
        for name in sorted(feasible - {self.active} - self.tried):
            card = self.profiles[name]
            if card.max_bits <= remaining and (self.active, name) not in self.failed_pairs:
                candidates.append(
                    Candidate(
                        name,
                        card.config.architecture,
                        card.config.mode,
                        card.config.quant_bits,
                        card.max_bits,
                        card.val_nmse_db,
                    )
                )
        if not candidates:
            return [], "no_probe_candidate"
        try:
            proposal = self.policy.shortlist(context, tuple(candidates))
        except TimeoutError:
            return [], "policy_timeout"
        except PolicyUnavailable as exc:
            return [], exc.reason
        allowed = {c.name for c in candidates}
        if (
            not isinstance(proposal, tuple)
            or len(proposal) > context.limit
            or any(type(name) is not str or name not in allowed for name in proposal)
            or len(set(proposal)) != len(proposal)
        ):
            return [], "invalid_proposal"
        return list(proposal), "policy_hold" if not proposal else None

    def begin(self, region, cap, pair_cap, *, ack=None, link_bad=False):
        if self.open_window is not None:
            raise ValueError("previous window must be closed")
        if not region or any(type(v) is not int or v < 0 for v in (cap, pair_cap)):
            raise ValueError("invalid region or payload limits")
        self.index += 1
        feasible = {
            name
            for name in self.supported
            if (bits := self.profiles[name].max_bits) is not None and bits <= cap
        }
        region_changed = self.region != region
        changed = region_changed or self.limits != (cap, pair_cap)
        trigger = "none"
        if changed:
            trigger = "region_entry" if region_changed else "budget_change"
        self.region, self.limits = region, (cap, pair_cap)
        self.bad_count = self.bad_count + 1 if link_bad else 0
        reason = "hold"
        if changed:
            self.failed_pairs.clear()
            self.tried.clear()
            self.reconsider = False
            self.bad_count = int(link_bad)
            self.queue.clear()
            self.pending = None
            if self.previous is not None:
                self._activate(self.previous if self.previous in feasible else None)
                self.previous = None
                reason = "context_rollback"
            self.resume_at = self.index
        if self.active not in feasible:
            self._activate(self.fallback if self.fallback in feasible else None)
            reason = "safe_fallback" if self.active else "no_safe_profile"
        if self.pending is not None:
            ticket = self.pending
            self.pending = None
            if ack == ticket:
                self.previous = self.active
                self._activate(ticket.candidate)
                reason = "activate_at_boundary"
            else:
                reason = "ack_missing_or_stale"
                self.resume_at = self.index + self.rules.cooldown
                self.queue.clear()
        peer, purpose = None, "service"
        if self.previous is not None:
            peer, purpose = self.previous, "postcheck"
        elif self.active is not None and self.index >= self.resume_at:
            retry = self.reconsider
            self.reconsider = False
            refresh = (
                changed or retry or (self.bad_count >= self.rules.bad_windows and not self.queue)
            )
            quota = self.rules.probe_windows
            if (refresh or self.queue) and quota is not None and self.spent_probes + 2 > quota:
                self.queue.clear()
                reason = "probe_budget_reserved_for_postcheck"
            elif refresh:
                if retry:
                    trigger = "probe_followup"
                else:
                    self.tried.clear()
                if not changed and not retry:
                    trigger = "sustained_quality_alarm"
                self.bad_count = 0
                history = list(self.history)
                if self.last_service_measurement is not None:
                    history.append(self.last_service_measurement)
                    history.sort(key=lambda sample: sample.window)
                context = SelectionContext(
                    self.index,
                    region,
                    trigger,
                    self.active,
                    cap,
                    pair_cap,
                    1 if self.adaptive else self.rules.shortlist,
                    None if quota is None else quota - self.spent_probes,
                    tuple(history),
                    len(self.tried) + 1,
                    self.rules.shortlist,
                )
                self.queue, hold_reason = self._shortlist(feasible, context)
                if self.adaptive and hold_reason:
                    self.resume_at = self.index + self.rules.cooldown
                if hold_reason and (reason == "hold" or hold_reason != "no_probe_candidate"):
                    reason = hold_reason
            if self.queue:
                peer, purpose = self.queue.pop(0), "validate"
                if self.adaptive:
                    self.tried.add(peer)
        if peer is not None:
            self.spent_probes += 1
        self.open_window = Window(
            self.index, region, self.active, self.generation, peer, purpose, reason, trigger
        )
        return self.open_window

    def finish(
        self,
        evidence=None,
        *,
        spatial_blocks=None,
        service_quality=None,
        service_bits=0,
        shadow_bits=0,
    ):
        window = self.open_window
        if window is None:
            raise ValueError("no open window")
        if evidence is not None and (not window.peer or evidence.window != window):
            raise ValueError("evidence belongs to a different window or model pair")
        usable = (
            evidence is not None
            and evidence.users >= self.rules.min_users
            and evidence.low is not None
            and evidence.high is not None
            and isfinite(evidence.low)
            and isfinite(evidence.high)
            and evidence.low <= evidence.high
        )
        decision = "hold"
        if window.purpose == "validate":
            if usable and evidence.low > self.rules.gain:
                self.serial += 1
                self.pending = Ticket(
                    self.serial,
                    self.active,
                    window.peer,
                    self.profiles[self.active].identity,
                    self.profiles[window.peer].identity,
                    self.index + 1,
                )
                self.queue.clear()
                decision = "prepare"
            else:
                decision = (
                    "reject" if usable and evidence.high <= self.rules.gain else "inconclusive"
                )
                if decision == "reject":
                    self.failed_pairs.add((self.active, window.peer))
                self.reconsider = self.adaptive and len(self.tried) < self.rules.shortlist
                if not self.queue and not self.reconsider:
                    self.resume_at = self.index + self.rules.cooldown
        elif window.purpose == "postcheck":
            # 区间始终为 新相对旧 的效用差。未能确认非劣也撤回这次试用。
            if usable and evidence.low >= -self.rules.post_loss:
                decision = "confirm"
            else:
                self.failed_pairs.add((self.previous, self.active))
                self._activate(self.previous)
                decision = "rollback"
            self.previous = None
            self.queue.clear()
            self.resume_at = self.index + self.rules.cooldown
        measurement = Observation(
            window.index,
            window.region,
            window.active,
            window.peer,
            window.purpose,
            decision,
            evidence.users if evidence else 0,
            evidence.low if usable else None,
            evidence.high if usable else None,
            spatial_blocks,
            service_quality if service_quality is not None and isfinite(service_quality) else None,
            service_bits,
            shadow_bits,
        )
        if window.peer is not None:
            self.history.append(measurement)
        elif measurement.service_quality is not None:
            self.last_service_measurement = measurement
        self.open_window = None
        return decision

    def _card_dict(self, name: str, active_bits: int, ref: str | None = None) -> dict:
        card = self.profiles[name]
        item = dict(
            name=card.name,
            version=card.identity,
            architecture=card.config.architecture,
            mode=card.config.mode,
            quant_bits=card.config.quant_bits,
            max_bits=card.max_bits,
            val_nmse_db=card.val_nmse_db,
            pair_max_bits=card.max_bits + active_bits,
        )
        if ref is not None:
            item["ref"] = ref
        return item

    def _snapshot_candidates(self, feasible: set[str], pair_cap: int) -> tuple[dict, ...]:
        if self.active is None:
            return ()
        active_bits = self.profiles[self.active].max_bits
        remaining = pair_cap - active_bits
        eligible = []
        for name in sorted(feasible - {self.active} - self.tried):
            card = self.profiles[name]
            if card.max_bits <= remaining and (self.active, name) not in self.failed_pairs:
                eligible.append(card)
        eligible.sort(key=lambda p: (p.val_nmse_db, p.max_bits, p.name))
        return tuple(
            self._card_dict(card.name, active_bits, ref=f"c{idx}")
            for idx, card in enumerate(eligible, 1)
        )

    def _serialize_snapshot(self, snap: Snapshot | None) -> dict | None:
        if snap is None:
            return None
        return dict(
            key=asdict(snap.key),
            generation=snap.generation,
            region_key=snap.region_key,
            active_name=snap.active_name,
            active_version=snap.active_version,
            active_card=dict(snap.active_card),
            cap_bits=snap.cap_bits,
            pair_cap_bits=snap.pair_cap_bits,
            wake_reasons=list(snap.wake_reasons),
            deadline_ms=snap.deadline_ms,
            allowed=sorted(snap.allowed),
            remaining_monitor_pilots=snap.remaining_monitor_pilots,
            remaining_probe_windows=snap.remaining_probe_windows,
            monitor_ceiling=snap.monitor_ceiling,
            attempt=snap.attempt,
            attempt_limit=snap.attempt_limit,
            candidates=[dict(c) for c in snap.candidates],
            ack_expired_prepare_window=snap.ack_expired_prepare_window,
            context_rollback_prepare_window=snap.context_rollback_prepare_window,
            ack_sent=dict(snap.ack_sent) if snap.ack_sent is not None else None,
        )

    @staticmethod
    def _deserialize_snapshot(data: dict | None) -> Snapshot | None:
        if data is None:
            return None
        return Snapshot(
            key=DecisionKey(**data["key"]),
            generation=data["generation"],
            region_key=data["region_key"],
            active_name=data["active_name"],
            active_version=data["active_version"],
            active_card=dict(data["active_card"]),
            cap_bits=data["cap_bits"],
            pair_cap_bits=data["pair_cap_bits"],
            wake_reasons=tuple(data["wake_reasons"]),
            deadline_ms=data["deadline_ms"],
            allowed=frozenset(data["allowed"]),
            remaining_monitor_pilots=data["remaining_monitor_pilots"],
            remaining_probe_windows=data["remaining_probe_windows"],
            monitor_ceiling=data["monitor_ceiling"],
            attempt=data["attempt"],
            attempt_limit=data["attempt_limit"],
            candidates=tuple(dict(c) for c in data["candidates"]),
            ack_expired_prepare_window=data.get("ack_expired_prepare_window"),
            context_rollback_prepare_window=data.get("context_rollback_prepare_window"),
            ack_sent=dict(data["ack_sent"]) if data.get("ack_sent") is not None else None,
        )

    @staticmethod
    def serialize_plan(plan: WindowPlan | None) -> dict | None:
        if plan is None:
            return None
        return dict(
            window=asdict(plan.window),
            monitor_requested=plan.monitor_requested,
            operation_id=plan.operation_id,
            revision=plan.revision,
            monitor_reserved_pilots=plan.monitor_reserved_pilots,
            ack_expired_prepare_window=plan.ack_expired_prepare_window,
            context_rollback_prepare_window=plan.context_rollback_prepare_window,
            ack_sent=dict(plan.ack_sent) if plan.ack_sent is not None else None,
        )

    @staticmethod
    def deserialize_plan(data: dict | None) -> WindowPlan | None:
        if data is None:
            return None
        return WindowPlan(
            window=Window(**data["window"]),
            monitor_requested=bool(data["monitor_requested"]),
            operation_id=data["operation_id"],
            revision=int(data.get("revision", 0)),
            monitor_reserved_pilots=int(data.get("monitor_reserved_pilots", 0)),
            ack_expired_prepare_window=data.get("ack_expired_prepare_window"),
            context_rollback_prepare_window=data.get("context_rollback_prepare_window"),
            ack_sent=dict(data["ack_sent"]) if data.get("ack_sent") is not None else None,
        )

    def export_state(self) -> dict:
        """导出完整确定性会话状态，供 SQLite 事务内构造私有会话副本。"""
        return dict(
            session_id=self.session_id,
            active=self.active,
            previous=self.previous,
            pending=asdict(self.pending) if self.pending else None,
            region=self.region,
            limits=list(self.limits) if self.limits else None,
            open_snapshot=self._serialize_snapshot(self.open_snapshot),
            closed_plan=self.serialize_plan(self.closed_plan),
            adaptive=self.adaptive,
            history=[asdict(h) for h in self.history],
            last_service_measurement=(
                asdict(self.last_service_measurement) if self.last_service_measurement else None
            ),
            tried=sorted(self.tried),
            reconsider=self.reconsider,
            monitor_wakeup_pending=self.monitor_wakeup_pending,
            queue=list(self.queue),
            spent_probes=self.spent_probes,
            reserved_probe_windows=self.reserved_probe_windows,
            spent_monitor_pilots=self.spent_monitor_pilots,
            reserved_monitor_pilots=self.reserved_monitor_pilots,
            monitor_pilot_budget=self.monitor_pilot_budget,
            pending_prepare_window=self.pending_prepare_window,
            previous_prepare_window=self.previous_prepare_window,
            failed_pairs=sorted([list(pair) for pair in self.failed_pairs]),
            index=self.index,
            generation=self.generation,
            revision=self.revision,
            serial=self.serial,
            bad_count=self.bad_count,
            resume_at=self.resume_at,
        )

    @classmethod
    def from_state(cls, profiles, fallback, supported, rules, state: dict) -> "Session":
        """从持久化状态构造完全隔离的私有 Session 实例。"""
        session = cls(
            profiles,
            fallback,
            supported,
            rules,
            adaptive=bool(state.get("adaptive", True)),
            session_id=state["session_id"],
            monitor_pilot_budget=state.get("monitor_pilot_budget"),
        )
        session.active = state["active"]
        session.previous = state["previous"]
        session.pending = Ticket(**state["pending"]) if state["pending"] else None
        session.region = state["region"]
        session.limits = tuple(state["limits"]) if state["limits"] else None
        session.open_snapshot = cls._deserialize_snapshot(state.get("open_snapshot"))
        session.closed_plan = cls.deserialize_plan(state.get("closed_plan"))
        session.open_window = session.closed_plan.window if session.closed_plan else None
        session.history = deque((Observation(**h) for h in state.get("history", [])), maxlen=8)
        lsm = state.get("last_service_measurement")
        session.last_service_measurement = Observation(**lsm) if lsm else None
        session.tried = set(state.get("tried", []))
        session.reconsider = bool(state.get("reconsider", False))
        session.monitor_wakeup_pending = bool(state.get("monitor_wakeup_pending", False))
        session.queue = list(state.get("queue", []))
        session.spent_probes = int(state.get("spent_probes", 0))
        session.reserved_probe_windows = int(state.get("reserved_probe_windows", 0))
        session.spent_monitor_pilots = int(state.get("spent_monitor_pilots", 0))
        session.reserved_monitor_pilots = int(state.get("reserved_monitor_pilots", 0))
        session.pending_prepare_window = state.get("pending_prepare_window")
        session.previous_prepare_window = state.get("previous_prepare_window")
        session.failed_pairs = {(a, b) for a, b in state.get("failed_pairs", [])}
        session.index = int(state.get("index", 0))
        session.generation = int(state.get("generation", 0))
        session.revision = int(state.get("revision", 0))
        session.serial = int(state.get("serial", 0))
        session.bad_count = int(state.get("bad_count", 0))
        session.resume_at = int(state.get("resume_at", 0))
        return session

    def begin_decision(
        self,
        region: str,
        cap: int,
        pair_cap: int,
        *,
        ack: Ticket | None = None,
        link_bad: bool = False,
        allow_probe: bool = True,
        allow_monitor: bool = True,
        monitor_ceiling: int = 512,
        deadline_ms: int = 60000,
        external_wake: tuple[str, ...] = (),
    ) -> Snapshot | WindowPlan:
        """Agent 模式阶段一：推进窗口边界、释放失效预留、返回锁定计划或只读决策快照。"""
        if self.open_snapshot is not None or self.closed_plan is not None:
            raise ValueError("previous window must be settled before begin_decision")
        if not region or any(type(v) is not int or v < 0 for v in (cap, pair_cap)):
            raise ValueError("invalid region or payload limits")

        self.index += 1
        feasible = {
            name
            for name in self.supported
            if (bits := self.profiles[name].max_bits) is not None and bits <= cap
        }
        region_changed = self.region != region
        changed = region_changed or self.limits != (cap, pair_cap)
        trigger = "region_entry" if region_changed else ("budget_change" if changed else "none")
        self.region, self.limits = region, (cap, pair_cap)
        self.bad_count = self.bad_count + 1 if link_bad else 0
        reason = "hold"
        ack_expired_win: int | None = None
        ctx_rollback_win: int | None = None
        ack_sent = asdict(ack) if ack is not None else None

        if changed:
            self.revision += 1
            self.failed_pairs.clear()
            self.tried.clear()
            self.reconsider = False
            self.monitor_wakeup_pending = False
            self.bad_count = int(link_bad)
            self.queue.clear()
            if self.pending is not None:
                ack_expired_win = self.pending_prepare_window
                self.pending = None
                self.pending_prepare_window = None
                if self.reserved_probe_windows > 0:
                    self.reserved_probe_windows -= 1
            if self.previous is not None:
                ctx_rollback_win = self.previous_prepare_window
                self._activate(self.previous if self.previous in feasible else None)
                self.previous = None
                self.previous_prepare_window = None
                reason = "context_rollback"
            self.resume_at = self.index

        if self.active not in feasible:
            self._activate(self.fallback if self.fallback in feasible else None)
            self.revision += 1
            reason = "safe_fallback" if self.active else "no_safe_profile"

        if self.pending is not None:
            ticket = self.pending
            prep_win = self.pending_prepare_window
            self.pending = None
            self.pending_prepare_window = None
            self.revision += 1
            if ack == ticket and ticket.candidate in feasible:
                self.previous = self.active
                self.previous_prepare_window = prep_win
                self._activate(ticket.candidate)
                reason = "activate_at_boundary"
            else:
                # 票据过期或失配：先于能力判定释放未执行的复核预留额度
                ack_expired_win = prep_win
                if self.reserved_probe_windows > 0:
                    self.reserved_probe_windows -= 1
                reason = "ack_missing_or_stale"
                self.resume_at = self.index + self.rules.cooldown
                self.queue.clear()

        if self.previous is not None:
            if self.reserved_probe_windows > 0:
                self.reserved_probe_windows -= 1
            self.spent_probes += 1
            plan = WindowPlan(
                window=Window(
                    self.index,
                    region,
                    self.active,
                    self.generation,
                    self.previous,
                    "postcheck",
                    reason,
                    trigger,
                ),
                monitor_requested=False,
                operation_id=None,
                revision=self.revision,
                ack_expired_prepare_window=ack_expired_win,
                context_rollback_prepare_window=ctx_rollback_win,
                ack_sent=ack_sent,
            )
            self.closed_plan = plan
            self.open_window = plan.window
            return plan

        if self.active is None:
            plan = WindowPlan(
                window=Window(
                    self.index, region, None, self.generation, None, "service", reason, trigger
                ),
                monitor_requested=False,
                operation_id=None,
                revision=self.revision,
                ack_expired_prepare_window=ack_expired_win,
                context_rollback_prepare_window=ctx_rollback_win,
                ack_sent=ack_sent,
            )
            self.closed_plan = plan
            self.open_window = plan.window
            return plan

        candidates = self._snapshot_candidates(feasible, pair_cap)
        probe_quota = self.rules.probe_windows
        remaining_probes = (
            None
            if probe_quota is None
            else max(0, probe_quota - self.spent_probes - self.reserved_probe_windows)
        )
        can_probe = (
            allow_probe
            and self.index >= self.resume_at
            and bool(candidates)
            and (remaining_probes is None or remaining_probes >= 2)
        )
        mon_budget = self.monitor_pilot_budget
        remaining_mon = (
            None
            if mon_budget is None
            else max(0, mon_budget - self.spent_monitor_pilots - self.reserved_monitor_pilots)
        )
        can_monitor = (
            allow_monitor
            and monitor_ceiling > 0
            and (remaining_mon is None or remaining_mon >= monitor_ceiling)
        )

        wake_reasons: list[str] = list(external_wake)
        if changed:
            wake_reasons.append(trigger)
        if self.monitor_wakeup_pending:
            # 监测结算唤醒独立于配对冷却与配对配额
            wake_reasons.append("monitor_ready")
            self.monitor_wakeup_pending = False
        retry = self.reconsider
        self.reconsider = False
        if retry:
            if can_probe:
                wake_reasons.append("probe_followup")
            elif remaining_probes is not None and remaining_probes < 2 and reason == "hold":
                reason = "probe_budget_reserved_for_postcheck"
        if self.bad_count >= self.rules.bad_windows and (can_probe or can_monitor):
            wake_reasons.append("sustained_quality_alarm")
            self.bad_count = 0

        if not wake_reasons or not (can_probe or can_monitor):
            plan = WindowPlan(
                window=Window(
                    self.index,
                    region,
                    self.active,
                    self.generation,
                    None,
                    "service",
                    reason,
                    trigger,
                ),
                monitor_requested=False,
                operation_id=None,
                revision=self.revision,
                ack_expired_prepare_window=ack_expired_win,
                context_rollback_prepare_window=ctx_rollback_win,
                ack_sent=ack_sent,
            )
            self.closed_plan = plan
            self.open_window = plan.window
            return plan

        allowed = {"hold"}
        if can_monitor:
            allowed.add("request_monitor")
        if can_probe:
            allowed.add("request_probe")

        active_bits = self.profiles[self.active].max_bits
        snapshot = Snapshot(
            key=DecisionKey(self.session_id, self.index, self.revision),
            generation=self.generation,
            region_key=region,
            active_name=self.active,
            active_version=self.profiles[self.active].identity,
            active_card=self._card_dict(self.active, active_bits),
            cap_bits=cap,
            pair_cap_bits=pair_cap,
            wake_reasons=tuple(dict.fromkeys(wake_reasons)),
            deadline_ms=deadline_ms,
            allowed=frozenset(allowed),
            remaining_monitor_pilots=remaining_mon,
            remaining_probe_windows=remaining_probes,
            monitor_ceiling=monitor_ceiling,
            attempt=len(self.tried) + 1,
            attempt_limit=self.rules.shortlist,
            candidates=candidates,
            ack_expired_prepare_window=ack_expired_win,
            context_rollback_prepare_window=ctx_rollback_win,
            ack_sent=ack_sent,
        )
        self.open_snapshot = snapshot
        return snapshot

    def apply_intent(
        self, intent: Intent, operation_id: str, *, now_ms: int | None = None
    ) -> tuple[Receipt, WindowPlan | None]:
        """Agent 模式阶段二：校验决策槽、revision、时限与配额，原子锁定当窗计划。"""
        snap = self.open_snapshot
        if snap is None:
            return (
                Receipt(
                    operation_id=operation_id,
                    status="stale",
                    reason="decision_closed",
                    public={"window_id": self.index, "revision": self.revision},
                ),
                None,
            )
        if intent.key != snap.key:
            return (
                Receipt(
                    operation_id=operation_id,
                    status="stale",
                    reason="revision_mismatch",
                    public={
                        "expected_revision": intent.key.revision,
                        "current_revision": snap.key.revision,
                        "window_id": snap.key.window_id,
                    },
                ),
                None,
            )
        if now_ms is not None and now_ms > snap.deadline_ms:
            return (
                Receipt(
                    operation_id=operation_id,
                    status="stale",
                    reason="deadline_exceeded",
                    public={"now_ms": now_ms, "deadline_ms": snap.deadline_ms},
                ),
                None,
            )
        if intent.action not in snap.allowed:
            return (
                Receipt(
                    operation_id=operation_id,
                    status="rejected",
                    reason="action_not_allowed",
                    public={"action": intent.action, "allowed": sorted(snap.allowed)},
                ),
                None,
            )

        trigger = snap.wake_reasons[0]
        if intent.action == "request_probe":
            cand_ver = intent.arguments.get("candidate_version")
            match = next((c for c in snap.candidates if c["version"] == cand_ver), None)
            if match is None:
                return (
                    Receipt(
                        operation_id=operation_id,
                        status="rejected",
                        reason="candidate_not_admissible",
                        public={"candidate_version": cand_ver},
                    ),
                    None,
                )
            quota = self.rules.probe_windows
            if quota is not None and self.spent_probes + self.reserved_probe_windows + 2 > quota:
                return (
                    Receipt(
                        operation_id=operation_id,
                        status="rejected",
                        reason="probe_quota_exhausted",
                        public={
                            "remaining": max(
                                0, quota - self.spent_probes - self.reserved_probe_windows
                            )
                        },
                    ),
                    None,
                )
            peer = match["name"]
            self.tried.add(peer)
            self.reserved_probe_windows += 2
            self.revision += 1
            plan = WindowPlan(
                window=Window(
                    self.index,
                    snap.region_key,
                    self.active,
                    self.generation,
                    peer,
                    "validate",
                    "policy_probe",
                    trigger,
                ),
                monitor_requested=False,
                operation_id=operation_id,
                revision=self.revision,
                ack_expired_prepare_window=snap.ack_expired_prepare_window,
                context_rollback_prepare_window=snap.context_rollback_prepare_window,
                ack_sent=snap.ack_sent,
            )
            public = dict(
                action="request_probe",
                window_id=self.index,
                revision=self.revision,
                candidate=peer,
                candidate_version=match["version"],
                reserved_probe_windows=2,
            )
        elif intent.action == "request_monitor":
            mon_budget = self.monitor_pilot_budget
            if (
                mon_budget is not None
                and self.spent_monitor_pilots + self.reserved_monitor_pilots + snap.monitor_ceiling
                > mon_budget
            ):
                return (
                    Receipt(
                        operation_id=operation_id,
                        status="rejected",
                        reason="monitor_budget_exhausted",
                        public={"monitor_ceiling": snap.monitor_ceiling},
                    ),
                    None,
                )
            self.reserved_monitor_pilots += snap.monitor_ceiling
            self.revision += 1
            plan = WindowPlan(
                window=Window(
                    self.index,
                    snap.region_key,
                    self.active,
                    self.generation,
                    None,
                    "service",
                    "policy_monitor",
                    trigger,
                ),
                monitor_requested=True,
                operation_id=operation_id,
                revision=self.revision,
                monitor_reserved_pilots=snap.monitor_ceiling,
                ack_expired_prepare_window=snap.ack_expired_prepare_window,
                context_rollback_prepare_window=snap.context_rollback_prepare_window,
                ack_sent=snap.ack_sent,
            )
            public = dict(
                action="request_monitor",
                window_id=self.index,
                revision=self.revision,
                reserved_monitor_pilots=snap.monitor_ceiling,
            )
        else:
            self.revision += 1
            plan = WindowPlan(
                window=Window(
                    self.index,
                    snap.region_key,
                    self.active,
                    self.generation,
                    None,
                    "service",
                    "policy_hold",
                    trigger,
                ),
                monitor_requested=False,
                operation_id=operation_id,
                revision=self.revision,
                ack_expired_prepare_window=snap.ack_expired_prepare_window,
                context_rollback_prepare_window=snap.context_rollback_prepare_window,
                ack_sent=snap.ack_sent,
            )
            public = dict(
                action="hold",
                window_id=self.index,
                revision=self.revision,
                reason=intent.arguments.get("reason", "policy_hold"),
            )

        self.closed_plan = plan
        self.open_window = plan.window
        self.open_snapshot = None
        return Receipt(
            operation_id=operation_id, status="accepted", reason="accepted", public=public
        ), plan

    def close_default_service(self, reason: str) -> WindowPlan:
        """超时、上下文超限或无合法动作时关闭决策槽，按正常在役服务推进。"""
        snap = self.open_snapshot
        if snap is None:
            if self.closed_plan is not None:
                return self.closed_plan
            raise ValueError("no open snapshot to close")
        self.revision += 1
        plan = WindowPlan(
            window=Window(
                self.index,
                snap.region_key,
                self.active,
                self.generation,
                None,
                "service",
                reason,
                snap.wake_reasons[0],
            ),
            monitor_requested=False,
            operation_id=None,
            revision=self.revision,
            ack_expired_prepare_window=snap.ack_expired_prepare_window,
            context_rollback_prepare_window=snap.context_rollback_prepare_window,
            ack_sent=snap.ack_sent,
        )
        self.closed_plan = plan
        self.open_window = plan.window
        self.open_snapshot = None
        return plan

    def settle_decision(
        self,
        plan: WindowPlan,
        measured: MeasuredWindow,
        *,
        settlement_id: str,
        thread_id: str,
    ) -> SettlementResult:
        """Agent 模式阶段三：校验实测归属、核销预留配额、更新在役/回退状态并发布公开结算。"""
        if self.closed_plan is None or self.closed_plan.window != plan.window:
            raise ValueError("measurement plan does not match closed window")
        window = plan.window
        evidence = measured.pair
        if evidence is not None and (not window.peer or evidence.window != window):
            raise ValueError("evidence belongs to a different window or model pair")
        usable = (
            evidence is not None
            and evidence.users >= self.rules.min_users
            and evidence.low is not None
            and evidence.high is not None
            and isfinite(evidence.low)
            and isfinite(evidence.high)
            and evidence.low <= evidence.high
        )

        decision = "monitored" if plan.monitor_requested else "hold"
        final_status = "settled"
        invalidated_prepare_window: int | None = None
        confirmed_prepare_window: int | None = None

        if window.purpose == "validate":
            self.spent_probes += 1
            if self.reserved_probe_windows > 0:
                self.reserved_probe_windows -= 1
            if usable and evidence.low > self.rules.gain:
                self.serial += 1
                self.pending = Ticket(
                    self.serial,
                    self.active,
                    window.peer,
                    self.profiles[self.active].identity,
                    self.profiles[window.peer].identity,
                    self.index + 1,
                )
                self.pending_prepare_window = window.index
                self.queue.clear()
                decision = "prepare"
                final_status = "pending_activation"
            else:
                # 验证未进入试用，立即释放未使用的复核预留
                if self.reserved_probe_windows > 0:
                    self.reserved_probe_windows -= 1
                decision = (
                    "reject" if usable and evidence.high <= self.rules.gain else "inconclusive"
                )
                if decision == "reject":
                    self.failed_pairs.add((self.active, window.peer))
                self.reconsider = len(self.tried) < self.rules.shortlist
                if not self.reconsider:
                    self.resume_at = self.index + self.rules.cooldown
        elif window.purpose == "postcheck":
            if usable and evidence.low >= -self.rules.post_loss:
                decision = "confirm"
                final_status = "confirmed"
                confirmed_prepare_window = self.previous_prepare_window
            else:
                self.failed_pairs.add((self.previous, self.active))
                self._activate(self.previous)
                decision = "rollback"
                final_status = "rolled_back"
                invalidated_prepare_window = self.previous_prepare_window
            self.previous = None
            self.previous_prepare_window = None
            self.queue.clear()
            self.resume_at = self.index + self.rules.cooldown
        elif plan.monitor_requested:
            self.reserved_monitor_pilots = max(
                0, self.reserved_monitor_pilots - plan.monitor_reserved_pilots
            )
            self.spent_monitor_pilots += int(measured.costs.get("monitor_pilot_symbols", 0))
            if measured.monitor_quality is not None and isfinite(measured.monitor_quality):
                self.monitor_wakeup_pending = True

        self.revision += 1
        service_bits = int(measured.costs.get("service_bits", 0))
        shadow_bits = int(measured.costs.get("shadow_bits", 0))
        pilot_symbols = int(measured.costs.get("pilot_symbols", 0))
        monitor_pilots = int(measured.costs.get("monitor_pilot_symbols", 0))
        quality = (
            float(measured.monitor_quality)
            if measured.monitor_quality is not None and isfinite(measured.monitor_quality)
            else None
        )
        measurement = Observation(
            window.index,
            window.region,
            window.active,
            window.peer,
            window.purpose,
            decision,
            measured.users,
            evidence.low if usable else None,
            evidence.high if usable else None,
            measured.spatial_blocks,
            quality,
            service_bits,
            shadow_bits,
        )
        if window.peer is not None:
            self.history.append(measurement)
        elif quality is not None:
            self.last_service_measurement = measurement

        active_ver = self.profiles[window.active].identity if window.active else None
        peer_ver = self.profiles[window.peer].identity if window.peer else None
        evidence_id = fingerprint(
            dict(
                session=self.session_id,
                window=window.index,
                region=window.region,
                active=window.active,
                peer=window.peer,
                purpose=window.purpose,
                decision=decision,
            )
        )[:24]
        confirmed_active = self.previous or self.active
        ticket_dict = asdict(self.pending) if self.pending else None
        public_record = dict(
            evidence_id=evidence_id,
            window_id=window.index,
            region=window.region,
            purpose=window.purpose,
            monitor_requested=plan.monitor_requested,
            active=window.active,
            active_version=active_ver,
            peer=window.peer,
            peer_version=peer_ver,
            users=measured.users,
            spatial_blocks=measured.spatial_blocks,
            gain_low=evidence.low if usable else None,
            gain_high=evidence.high if usable else None,
            monitor_quality=quality,
            service_bits=service_bits,
            shadow_bits=shadow_bits,
            pilot_symbols=pilot_symbols,
            monitor_pilot_symbols=monitor_pilots,
            max_service_bits=int(measured.costs.get("max_service_bits", 0)),
            max_pair_bits=int(measured.costs.get("max_pair_bits", 0)),
            stale_reports_dropped=int(measured.costs.get("stale_reports_dropped", 0)),
            ack=plan.ack_sent,
            initial_status=decision,
            final_status=final_status,
            confirmed=confirmed_active,
            reason=window.reason,
            trigger=window.trigger,
            operation_id=plan.operation_id,
        )
        event = Event(
            event_id=f"settled:{settlement_id}",
            seq=0,
            thread_id=thread_id,
            kind="measurement_settled",
            payload=dict(public_record),
            window_key=DecisionKey(self.session_id, window.index, self.revision),
        )
        self.closed_plan = None
        self.open_window = None
        return SettlementResult(
            settlement_id=settlement_id,
            evidence_id=evidence_id,
            key=WindowKey(self.session_id, window.index),
            revision=self.revision,
            region_key=window.region,
            purpose=window.purpose,
            active=window.active,
            active_version=active_ver,
            peer=window.peer,
            peer_version=peer_ver,
            decision=decision,
            final_status=final_status,
            confirmed_active=confirmed_active,
            ticket=ticket_dict,
            public_record=public_record,
            public_event=event,
            invalidated_prepare_window=invalidated_prepare_window,
            confirmed_prepare_window=confirmed_prepare_window,
        )
