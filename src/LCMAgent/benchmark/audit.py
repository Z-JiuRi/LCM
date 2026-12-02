"""以冻结的提议及证据重放 Session，不调用策略或网络，先核对状态，再允许评分。"""

from dataclasses import asdict, replace
from functools import lru_cache

import numpy as np

from ..engine.session import Rules
from ..env.replay import ReplayRadio
from ..policies.base import PolicyUnavailable
from .artifacts import digest
from .policy import POLICIES, Policy, public_request
from .runner import begin_window, confirmed, initial_model, start_session, versions


class Decisions:
    def __init__(self, calls, profiles, run):
        self.calls = iter(calls)
        self.profiles = profiles
        self.mask = run["mask_intervals"]
        kind = run["policy"]
        if kind not in POLICIES:
            raise ValueError("unrecognized policy")
        self.deterministic = (
            None
            if kind.startswith("llm-")
            else Policy(kind, profiles, run["threshold"], self.mask, None)
        )

    def shortlist(self, context, candidates):
        call = next(self.calls, None)
        public = public_request(context, candidates, self.profiles, self.mask)
        if (
            call is None
            or call["request"] != digest(public)
            or call["window"] != context.window
            or call["region"] != context.region
            or call["attempt"] != context.attempt
            or call["admissible"] != [c.name for c in candidates]
            or call["active_card"] != public["context"]["active_card"]
            or call["prior_observations"] != public["context"]["history"]
        ):
            raise ValueError("recorded decision differs from public inputs")
        status = call["status"]
        names = tuple(call["candidates"])
        if self.deterministic is not None:
            expected = self.deterministic.shortlist(context, candidates)
            if names != expected or status != ("propose" if expected else "hold"):
                raise ValueError("recorded proposal differs from deterministic policy")
        if status == "propose" and names:
            return names
        if status == "hold" and not names:
            return ()
        if (
            status in ("invalid_proposal", "policy_error", "policy_timeout", "trace_miss")
            and not names
        ):
            raise PolicyUnavailable(status)
        raise ValueError("inconsistent recorded policy outcome")


def paired_measurements(plan, bank, data):
    radio = ReplayRadio(bank, plan["seed"], 0.01, 0.1)

    @lru_cache(maxsize=4096)
    def measure(region, step, window):
        rows = plan["parcels"][region]["windows"][step]
        observation = data.get(region, rows)
        ev, costs, _ = radio.measure(replace(window, region=region), *observation, Rules())
        return replace(ev, window=window), costs

    return measure


def audit(plan, bank, data, run, measure):
    if (
        run["plan"] != digest(plan)
        or run["versions"] != versions(bank)
        or run["inputs"] != data.fingerprints
        or len(run["cases"]) != len(plan["cases"])
    ):
        raise ValueError("run does not match complete plan, inputs or bank")
    for case, record in zip(plan["cases"], run["cases"], strict=True):
        initial = initial_model(case, plan, bank)
        if (record["id"], record["initial"], record["condition"]) != (
            case["id"],
            initial,
            case["condition"],
        ):
            raise ValueError("wrong case identity or initial model")
        policy = Decisions(record["calls"], bank.profiles, run)
        session = start_session(bank, case, initial, run["policy"], policy)
        for visit, (st, logged) in enumerate(
            zip(case["stations"], record["stations"], strict=True), 1
        ):
            keys = ("parcel", "cap", "pair", "distance")
            if any(st[k] != logged[k] for k in keys) or logged["entry"] != confirmed(session):
                raise ValueError("wrong station identity or entry")
            windows = plan["parcels"][st["parcel"]]["windows"]
            for step, (rows, e) in enumerate(zip(windows, logged["events"], strict=True), 1):
                window = begin_window(session, case, visit, st, last=step == len(windows))
                if any(e[k] != v for k, v in asdict(window).items()):
                    raise ValueError("recorded action or generation differs from session")
                if step == 1 and window.active != logged["active"]:
                    raise ValueError("incorrect station start")
                pilots = 2 * len(rows) * 8 * 4 if window.peer else 0
                stale = len(rows) if st["stale"] and window.index > 1 else 0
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
                    # 接近阈值时按原始全精度证据重放在线判决。
                    ev = replace(ev, low=lo, high=hi)
                elif lo is not None or hi is not None:
                    raise ValueError("unexpected service evidence")
                decision = session.finish(
                    ev,
                    spatial_blocks=e.get("spatial_blocks"),
                    service_bits=e["service_bits"],
                    shadow_bits=e["shadow_bits"],
                )
                if decision != e["decision"] or e["confirmed"] != confirmed(session):
                    raise ValueError("recorded settlement differs from evidence and ACK")
            if session.previous or session.pending or logged["exit"] != confirmed(session):
                raise ValueError("unconfirmed station exit")
        if next(policy.calls, None) is not None:
            raise ValueError("unused policy decision")
