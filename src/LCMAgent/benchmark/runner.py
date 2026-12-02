"""在线执行器只读取公共计划和 A–C 的 CSI。"""

import math
import os
import time
from dataclasses import asdict, replace
from pathlib import Path

import numpy as np

from ..engine.session import Rules, Session
from ..env.measurement import derive_seed
from ..env.replay import ReplayRadio
from ..policies.llm import DEFAULT_ENV
from .artifacts import digest, read_json, write_json
from .plan import FALLBACK
from .policy import POLICIES, Policy, make_tape, model_card
from .radio import Data


def versions(bank):
    return {
        n: dict(identity=p.identity, card=model_card(p), val_source=p.val_source)
        for n, p in sorted(bank.profiles.items())
    }


def initial_model(case, plan, bank):
    cap = case["stations"][0]["cap"]
    feasible = sorted(
        n for n, p in bank.profiles.items() if p.max_bits is not None and p.max_bits <= cap
    )
    if FALLBACK not in feasible:
        raise ValueError(f"missing feasible safety profile {FALLBACK}")
    initial = case["initial"]
    if initial == "random":
        rng = np.random.default_rng(
            derive_seed(plan["seed"], plan["suite"], 0, "initial", "bank", 0)
        )
        initial = str(rng.choice(feasible))
    if initial not in feasible:
        raise ValueError(f"unavailable initial model {initial}")
    return initial


def confirmed(session):
    return session.previous or session.active


class BenchmarkSession(Session):
    allow_proposals = True

    def _shortlist(self, feasible, context):
        if not self.allow_proposals:
            return [], "station_last_window"
        return super()._shortlist(feasible, context)


def start_session(bank, case, initial, kind, policy):
    session = BenchmarkSession(
        bank.profiles,
        FALLBACK,
        bank.profiles,
        Rules(probe_windows=case["quota"]),
        policy=policy,
        adaptive=kind not in ("hold", "rule"),
    )
    session._activate(initial)
    return session


def begin_window(session, visit, station, step, *, last):
    # 末窗的新提案没有本站复核机会，已安排的复核不受此限制。
    session.allow_proposals = not last
    dropped_queue = last and bool(session.queue)
    if dropped_queue:
        session.queue.clear()
    ticket = session.pending if step != station["drop_ack"] else None
    window = session.begin(
        f"region-{visit}",
        station["cap"],
        station["pair"],
        ack=ticket,
    )
    if dropped_queue and window.purpose == "service" and window.reason == "hold":
        window = session.open_window = replace(window, reason="station_last_window")
    return window, asdict(ticket) if ticket else None


def episode(bank, data, plan, case, kind, threshold, mask, tape):
    policy = Policy(kind, bank.profiles, threshold, mask, tape)
    initial = initial_model(case, plan, bank)
    session = start_session(bank, case, initial, kind, policy)
    radio = ReplayRadio(bank, plan["seed"], 0.01, 0.1)
    results = []
    for visit, station in enumerate(case["stations"], 1):
        region = station["parcel"]
        windows = plan["parcels"][region]["windows"]
        entry = confirmed(session)
        events = []
        for step, indices in enumerate(windows, 1):
            w, ack = begin_window(session, visit, station, step, last=step == len(windows))
            if w.active is None:
                raise ValueError("no feasible active version")
            clean, ids, delays, pos = data.get(region, indices)
            physical = replace(w, region=region)
            evidence, costs, _ = radio.measure(
                physical,
                clean,
                ids,
                delays,
                pos,
                session.rules,
                delayed=step == station["late_report"],
            )
            if (
                costs["max_service_bits"] > station["cap"]
                or costs["max_pair_bits"] > station["pair"]
            ):
                raise ValueError("admitted payload exceeds budget")
            if evidence:
                evidence = replace(evidence, window=w)
            decision = session.finish(
                evidence,
                spatial_blocks=costs.get("spatial_blocks"),
                service_bits=costs["service_bits"],
                shadow_bits=costs["shadow_bits"],
            )
            events.append(
                dict(
                    **asdict(w),
                    ack=ack,
                    prepared=asdict(session.pending) if session.pending else None,
                    decision=decision,
                    confirmed=confirmed(session),
                    **costs,
                    low=evidence.low if evidence else None,
                    high=evidence.high if evidence else None,
                )
            )
        if session.pending or session.previous:
            raise RuntimeError("station terminated before settlement")
        results.append(
            dict(
                parcel=region,
                cap=station["cap"],
                pair=station["pair"],
                distance=station["distance"],
                entry=entry,
                active=events[0]["active"],
                exit=confirmed(session),
                events=events,
            )
        )
    return dict(
        id=case["id"],
        condition=case["condition"],
        initial=initial,
        stations=results,
        calls=policy.calls,
    )


def policy_threshold(kind, threshold, mask, suite):
    if kind not in POLICIES or type(mask) is not bool:
        raise ValueError("invalid policy or interval mask")
    if mask and suite != "dev":
        raise ValueError("interval masking is a development ablation")
    if kind == "rule-hold":
        threshold = 0.5 if threshold is None else threshold
        if (
            isinstance(threshold, bool)
            or not isinstance(threshold, (float, int))
            or not math.isfinite(threshold)
            or threshold < 0
        ):
            raise ValueError("rule-hold requires a finite nonnegative threshold")
    elif threshold is not None:
        raise ValueError("--threshold is only used by rule-hold")
    return threshold


def run(plan_dir, bank, kind, out, *, threshold=None, label=None, trace=None, env=None, mask=False):
    out = Path(out)
    if out.exists():
        raise FileExistsError(out)
    if (trace is not None and not kind.startswith("llm-")) or (
        env is not None and kind != "llm-live"
    ):
        raise ValueError("unexpected LLM options")
    trace = Path(trace) if trace else out.with_suffix(".trace.json")
    if kind.startswith("llm-") and trace.resolve() == out.resolve():
        raise ValueError("trace and output collide")
    if kind == "llm-live" and trace.exists():
        raise FileExistsError(trace)
    plan = read_json(Path(plan_dir) / "plan.json")
    threshold = policy_threshold(kind, threshold, mask, plan["suite"])
    pid = digest(plan)
    data = Data(plan, bank)
    vid = versions(bank)
    tape = make_tape(
        kind, pid, vid, mask, trace, env or DEFAULT_ENV, development=plan["suite"] == "dev"
    )
    start = time.monotonic()
    results = [episode(bank, data, plan, c, kind, threshold, mask, tape) for c in plan["cases"]]
    result = dict(
        plan=pid,
        versions=vid,
        inputs=data.fingerprints,
        policy=kind,
        label=label or kind,
        threshold=threshold,
        mask_intervals=mask,
        cases=results,
        seconds=time.monotonic() - start,
    )
    if tape:
        stored = tape.complete()
        result.update(
            model=tape.model,
            trace_digest=digest(stored),
            trace_path=os.path.relpath(trace.resolve(), out.resolve().parent),
        )
        if kind == "llm-live":
            write_json(trace, stored)
    try:
        write_json(out, result)
    except BaseException:
        if kind == "llm-live":
            trace.unlink(missing_ok=True)
        raise
    return result
