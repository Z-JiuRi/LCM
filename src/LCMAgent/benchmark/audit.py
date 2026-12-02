"""重放确定性策略或 LLM 录制，核对每次提议、实测证据与状态机结算。"""

from dataclasses import asdict, replace
from functools import lru_cache

import numpy as np

from ..engine.session import Rules
from ..env.replay import ReplayRadio
from .artifacts import digest
from .policy import Policy, make_tape
from .runner import (
    begin_window,
    confirmed,
    initial_model,
    policy_threshold,
    start_session,
    versions,
)


class Decisions(Policy):
    """重算每次公开提议；LLM 只重放已冻结的录制文件。"""

    def __init__(self, record, profiles, run, tape):
        super().__init__(run["policy"], profiles, run["threshold"], run["mask_intervals"], tape)
        self.expected = iter(record["calls"])

    def shortlist(self, context, candidates):
        expected = next(self.expected, None)
        try:
            return super().shortlist(context, candidates)
        finally:
            if not self.calls or self.calls[-1] != expected:
                raise ValueError(
                    "recorded proposal differs from deterministic policy or LLM transcript"
                )


def paired_measurements(plan, bank, data):
    radio = ReplayRadio(bank, plan["seed"], 0.01, 0.1)

    @lru_cache(maxsize=4096)
    def measure(region, step, window):
        rows = plan["parcels"][region]["windows"][step]
        observation = data.get(region, rows)
        ev, costs, _ = radio.measure(replace(window, region=region), *observation, Rules())
        return replace(ev, window=window), costs

    return measure


def audit(plan, bank, data, run, measure, run_path):
    if (
        run["threshold"]
        != policy_threshold(run["policy"], run["threshold"], run["mask_intervals"], plan["suite"])
        or run["plan"] != digest(plan)
        or run["versions"] != versions(bank)
        or run["inputs"] != data.fingerprints
        or len(run["cases"]) != len(plan["cases"])
    ):
        raise ValueError("run does not match complete plan, inputs or bank")
    tape = None
    if run["policy"].startswith("llm-"):
        tape = make_tape(
            "llm-replay",
            run["plan"],
            run["versions"],
            run["mask_intervals"],
            run_path.parent / run["trace_path"],
            None,
        )
        if tape.model != run["model"]:
            raise ValueError("run and transcript identify different LLMs")
    for case, record in zip(plan["cases"], run["cases"], strict=True):
        initial = initial_model(case, plan, bank)
        if (record["id"], record["initial"], record["condition"]) != (
            case["id"],
            initial,
            case["condition"],
        ):
            raise ValueError("wrong case identity or initial model")
        policy = Decisions(record, bank.profiles, run, tape)
        session = start_session(bank, case, initial, run["policy"], policy)
        previous_rows = 0
        for visit, (st, logged) in enumerate(
            zip(case["stations"], record["stations"], strict=True), 1
        ):
            keys = ("parcel", "cap", "pair", "distance")
            if any(st[k] != logged[k] for k in keys) or logged["entry"] != confirmed(session):
                raise ValueError("wrong station identity or entry")
            windows = plan["parcels"][st["parcel"]]["windows"]
            for step, (rows, e) in enumerate(zip(windows, logged["events"], strict=True), 1):
                window, ack = begin_window(session, visit, st, step, last=step == len(windows))
                if e["ack"] != ack:
                    raise ValueError("logged ACK differs from frozen schedule and ticket")
                if any(e[k] != v for k, v in asdict(window).items()):
                    raise ValueError("recorded action or generation differs from session")
                if step == 1 and window.active != logged["active"]:
                    raise ValueError("incorrect station start")
                pilots = 2 * len(rows) * 8 * 4 if window.peer else 0
                stale = previous_rows if step == st["late_report"] else 0
                previous_rows = len(rows)
                if (
                    pilots != e["pilot_symbols"]
                    or stale != e["stale_reports_dropped"]
                    or not 0 <= e["max_service_bits"] <= st["cap"]
                    or not 0 <= e["max_pair_bits"] <= st["pair"]
                ):
                    raise ValueError("invalid feedback, pilot or stale-report accounting")
                lo, hi = e["low"], e["high"]
                ev = None
                if window.peer:
                    ev, costs = measure(st["parcel"], step - 1, window)
                    for recorded, measured in ((lo, ev.low), (hi, ev.high)):
                        if recorded is None and measured is None:
                            continue
                        if (
                            recorded is None
                            or measured is None
                            or not np.isclose(recorded, measured, rtol=1e-6, atol=1e-8)
                        ):
                            raise ValueError("recorded interval differs from measured pilots")
                    if any(e[k] != v for k, v in costs.items() if k != "stale_reports_dropped"):
                        raise ValueError(
                            "recorded paired-window cost differs from measured reports"
                        )
                    if lo is not None:
                        if window.purpose == "postcheck":
                            same_verdict = (lo >= -session.rules.post_loss) == (
                                ev.low >= -session.rules.post_loss
                            )
                        else:
                            same_verdict = (
                                (lo > session.rules.gain),
                                (hi <= session.rules.gain),
                            ) == (ev.low > session.rules.gain, ev.high <= session.rules.gain)
                        if not same_verdict:
                            raise ValueError(
                                "recorded interval crosses a different decision threshold"
                            )
                    # 保留实际在线呈给后续策略的全精度公开值。
                    ev = replace(ev, low=lo, high=hi)
                elif lo is not None or hi is not None:
                    raise ValueError("unexpected service evidence")
                decision = session.finish(
                    ev,
                    spatial_blocks=e.get("spatial_blocks"),
                    service_bits=e["service_bits"],
                    shadow_bits=e["shadow_bits"],
                )
                if e["prepared"] != (asdict(session.pending) if session.pending else None):
                    raise ValueError("wrong prepared ticket")
                if decision != e["decision"] or e["confirmed"] != confirmed(session):
                    raise ValueError("recorded settlement differs from evidence and ACK")
            if session.previous or session.pending or logged["exit"] != confirmed(session):
                raise ValueError("unconfirmed station exit")
        if next(policy.expected, None) is not None:
            raise ValueError("unused policy decision")
    if tape and digest(tape.complete()) != run["trace_digest"]:
        raise ValueError("run and LLM transcript digest differ")
