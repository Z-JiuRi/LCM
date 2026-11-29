"""同一会话每窗口一个动作。控制器只接触模型卡、预算、ACK 和配对效用区间。"""

from dataclasses import dataclass
from math import isfinite

from ..policies.base import (
    Candidate,
    CandidatePolicy,
    Outcome,
    PolicyUnavailable,
    SelectionContext,
)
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
    # queue：一次取得至多 shortlist 个候选依次验证（原行为）。
    # requery：每次触发至多试 shortlist 个候选，每次只要一个；被拒或证据不足后下一窗口重询。
    selection: str = "queue"
    history: int = 16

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
        if self.selection not in ("queue", "requery"):
            raise ValueError("selection must be 'queue' or 'requery'")
        if type(self.history) is not int or self.history < 0:
            raise ValueError("history must be a nonnegative integer")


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
        self, profiles, fallback, supported, rules=Rules(), *, policy: CandidatePolicy | None = None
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
        self.profiles = profiles
        self.fallback = fallback
        self.supported = supported
        self.rules = rules
        self.policy = RulePolicy() if policy is None else policy
        self.active = self.previous = self.pending = None
        self.region = self.limits = self.open_window = None
        self.queue = []
        self.spent_probes = 0
        self.failed_pairs = set()
        self.history = []  # 已结算配对窗口的公开摘要
        self.round_tried, self.round_attempts, self.requery_due = set(), 0, False
        self.index = self.generation = self.serial = self.bad_count = self.resume_at = 0

    def _end_round(self):
        self.round_tried.clear()
        self.round_attempts, self.requery_due = 0, False

    def _settle(self, window, evidence, decision):
        users = evidence.users if evidence is not None else 0
        bounds = [
            v if v is not None and isfinite(v) else None
            for v in ((evidence.low, evidence.high) if evidence is not None else (None, None))
        ]
        self.history.append(
            Outcome(window.index, window.region, window.purpose, window.active, window.peer,
                    decision, users, *bounds)
        )

    def _activate(self, name):
        if self.active != name:
            self.active = name
            self.generation += 1

    def _shortlist(self, feasible, context):
        remaining = context.pair_cap_bits - self.profiles[self.active].max_bits
        candidates = []
        for name in sorted(feasible - {self.active}):
            card = self.profiles[name]
            if (
                card.max_bits <= remaining
                and (self.active, name) not in self.failed_pairs
                and name not in self.round_tried
            ):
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
            return [], "policy_" + str(exc.reason)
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
            self._end_round()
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
                self.requery_due = False
        peer, purpose = None, "service"
        if self.previous is not None:
            peer, purpose = self.previous, "postcheck"
        elif self.active is not None and self.index >= self.resume_at:
            alarm = self.bad_count >= self.rules.bad_windows and not self.queue
            refresh = changed or alarm or self.requery_due
            quota = self.rules.probe_windows
            if (refresh or self.queue) and quota is not None and self.spent_probes + 2 > quota:
                self.queue.clear()
                self.requery_due = False
                reason = "probe_budget_reserved_for_postcheck"
            elif refresh:
                if self.requery_due and not changed:
                    trigger = "requery"
                else:
                    self._end_round()
                    if not changed:
                        trigger = "sustained_quality_alarm"
                self.requery_due = False
                self.bad_count = 0
                requery = self.rules.selection == "requery"
                context = SelectionContext(
                    self.index,
                    region,
                    trigger,
                    self.active,
                    cap,
                    pair_cap,
                    1 if requery else self.rules.shortlist,
                    tuple(self.history[-self.rules.history:]) if self.rules.history else (),
                    self.round_attempts + 1,
                )
                self.queue, hold_reason = self._shortlist(feasible, context)
                if hold_reason and (reason == "hold" or hold_reason != "no_probe_candidate"):
                    reason = hold_reason
            if self.queue:
                peer, purpose = self.queue.pop(0), "validate"
                self.round_tried.add(peer)
                self.round_attempts += 1
        if peer is not None:
            self.spent_probes += 1
        self.open_window = Window(
            self.index, region, self.active, self.generation, peer, purpose, reason, trigger
        )
        return self.open_window

    def finish(self, evidence=None):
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
                if (
                    self.rules.selection == "requery"
                    and self.round_attempts < self.rules.shortlist
                ):
                    self.requery_due = True
                elif not self.queue:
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
            self.requery_due = False
            self.resume_at = self.index + self.rules.cooldown
        if window.purpose in ("validate", "postcheck"):
            self._settle(window, evidence, decision)
        self.open_window = None
        return decision
