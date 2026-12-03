"""基于现有 Session 的 Agent 窗口准入与结算。"""

from collections import deque
from dataclasses import asdict, replace
from math import isfinite

from ..engine.session import Session, Ticket, Window
from ..env.measurement import NC
from ..policies.base import Observation


STATE_FIELDS = (
    "active", "previous", "region", "reconsider", "queue", "spent_probes",
    "index", "generation", "serial", "bad_count", "resume_at", "spent_pilots",
    "reserved_pilots", "postcheck_reserved", "monitor_ready", "probe_origin",
    "invalidated_probe",
)


def monitor_pilots(rows):
    return rows * len(range(0, NC, 8)) * 4


class AgentSession(Session):
    def __init__(self, profiles, fallback, supported, rules, monitor_budget):
        super().__init__(profiles, fallback, supported, rules, adaptive=True)
        self.monitor_budget = monitor_budget
        self.spent_pilots = self.reserved_pilots = 0
        self.postcheck_reserved = self.monitor_ready = False
        self.probe_origin = self.invalidated_probe = None

    def dump(self):
        return dict(
            **{field: getattr(self, field) for field in STATE_FIELDS},
            limits=self.limits,
            pending=asdict(self.pending) if self.pending else None,
            open_window=asdict(self.open_window) if self.open_window else None,
            tried=sorted(self.tried), failed_pairs=sorted(self.failed_pairs),
            history=[asdict(item) for item in self.history],
            last_service_measurement=(
                asdict(self.last_service_measurement) if self.last_service_measurement else None
            ),
        )

    def load(self, state):
        for field in STATE_FIELDS:
            setattr(self, field, state[field])
        self.limits = tuple(state["limits"]) if state["limits"] is not None else None
        self.pending = Ticket(**state["pending"]) if state["pending"] else None
        self.open_window = Window(**state["open_window"]) if state["open_window"] else None
        self.tried = set(state["tried"])
        self.failed_pairs = set(map(tuple, state["failed_pairs"]))
        self.history = deque(map(lambda item: Observation(**item), state["history"]), maxlen=8)
        last = state["last_service_measurement"]
        self.last_service_measurement = Observation(**last) if last else None
        return self

    def card(self, name):
        p = self.profiles[name]
        return dict(
            name=name, version=p.identity, architecture=p.config.architecture,
            mode=p.config.mode, bits=p.config.quant_bits, max_bits=p.max_bits,
            val_nmse_db=p.val_nmse_db, validation_source=p.val_source,
        )

    def open(self, *, region, cap, pair_cap, ack, link_bad, rows, allow_probe):
        ready = self.monitor_ready and self.region == region
        self.monitor_ready = False
        previous_pending = self.pending
        previous_trial = self.previous
        feasible, changed, trigger, reason = self._advance_boundary(
            region, cap, pair_cap, ack=self.pending if ack else None, link_bad=link_bad
        )
        self.invalidated_probe = None
        if previous_pending is not None and reason != "activate_at_boundary":
            self.invalidated_probe = self.probe_origin
            self.probe_origin = None
            self.postcheck_reserved = False
        if previous_trial is not None and self.previous is None:
            self.invalidated_probe = self.probe_origin
            self.probe_origin = None
            self.postcheck_reserved = False
        if self.previous is not None:
            self.spent_probes += 1
            self.postcheck_reserved = False
            self.open_window = Window(
                self.index, region, self.active, self.generation, self.previous,
                "postcheck", reason, trigger,
            )
            return None
        retry = self.reconsider
        alarm = self.bad_count >= self.rules.bad_windows
        if self.active is None or not (changed or ready or retry or alarm):
            self.open_window = Window(
                self.index, region, self.active, self.generation, None, "service", reason, trigger
            )
            return None
        self.reconsider = False
        self.bad_count = 0
        if not (changed or retry) and alarm:
            self.tried.clear()
        if trigger == "none":
            trigger = "monitor_ready" if ready else "probe_followup" if retry else "sustained_quality_alarm"
        self.open_window = Window(
            self.index, region, self.active, self.generation, None, "service", reason, trigger
        )
        current = self.card(self.active)
        choices = [
            self.card(name) for name in feasible - self.tried - {self.active}
            if (self.active, name) not in self.failed_pairs
            and self.profiles[name].max_bits + current["max_bits"] <= pair_cap
        ]
        choices.sort(key=lambda item: (item["val_nmse_db"], item["max_bits"], item["name"]))
        for index, item in enumerate(choices, 1):
            item["ref"] = f"c{index}"
        quotas = self.rules.probe_windows
        remaining = None if quotas is None else quotas - self.spent_probes
        allowed = ["hold"]
        if allow_probe and choices and self.index >= self.resume_at and (remaining is None or remaining >= 2):
            allowed.append("request_probe")
        estimate = monitor_pilots(rows)
        if estimate <= self.monitor_budget - self.spent_pilots:
            allowed.append("request_monitor")
        return dict(
            window=self.index, region=region, generation=self.generation, trigger=trigger,
            active=current, cap_bits=cap, pair_cap_bits=pair_cap,
            allowed=allowed, candidates=choices, remaining_probes=remaining,
            remaining_monitor_pilots=self.monitor_budget - self.spent_pilots,
            monitor_quote=estimate,
        )

    def apply(self, snapshot, name, args):
        if self.open_window is None or snapshot["window"] != self.index:
            return dict(status="rejected", reason="stale_window")
        if name not in snapshot["allowed"]:
            return dict(status="rejected", reason="unavailable_action")
        if name == "request_probe":
            peer = next((item for item in snapshot["candidates"] if item["ref"] == args["candidate"]), None)
            if not peer or self.profiles[peer["name"]].identity != peer["version"]:
                return dict(status="rejected", reason="unknown_candidate")
            self.open_window = replace(self.open_window, peer=peer["name"], purpose="validate",
                                       reason="policy_probe")
            self.tried.add(peer["name"])
            self.spent_probes += 1
            self.postcheck_reserved = True
            self.probe_origin = self.index
        elif name == "request_monitor":
            self.reserved_pilots = snapshot["monitor_quote"]
            self.open_window = replace(self.open_window, reason="policy_monitor")
        else:
            self.open_window = replace(self.open_window, reason="policy_hold")
        return dict(status="accepted", action=name, window=self.index)

    def settle(self, evidence, costs):
        window = self.open_window
        monitor = costs.get("monitor_pilot_symbols", 0)
        quality = costs.get("service_quality")
        if monitor != self.reserved_pilots or self.spent_pilots + monitor > self.monitor_budget:
            raise ValueError("监测导频与预留不符")
        cap, pair = self.limits
        if costs["max_service_bits"] > cap or costs["max_pair_bits"] > pair:
            raise ValueError("实际反馈超过上限")
        decision = self.finish(
            evidence, spatial_blocks=costs.get("spatial_blocks"), service_quality=quality,
            service_bits=costs["service_bits"], shadow_bits=costs["shadow_bits"],
        )
        self.spent_pilots += monitor
        self.reserved_pilots = 0
        self.monitor_ready = bool(monitor and quality is not None and isfinite(quality))
        updates = []
        if self.invalidated_probe is not None:
            updates.append(dict(window=self.invalidated_probe, status="cancelled"))
            self.invalidated_probe = None
        if window.purpose == "postcheck":
            updates.append(dict(window=self.probe_origin, status=decision))
            self.probe_origin = None
        elif window.purpose == "validate" and decision != "prepare":
            self.postcheck_reserved = False
            self.probe_origin = None
        return decision, updates
