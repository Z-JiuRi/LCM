"""重放确定性策略或 LLM 录制，核对每次提议、实测证据与状态机结算。"""

from dataclasses import asdict, replace
from functools import lru_cache

import numpy as np

from ..agent.contracts import BudgetConfig
from ..agent.memory import MemorySnapshot, make_budget_tier
from ..agent.skills import SkillManifest
from ..agent.trace import measurement_protocol_digest
from ..engine.session import Rules
from ..env.replay import ReplayRadio
from .artifacts import digest, read_json
from .policy import AGENT_POLICIES, Policy, make_tape
from .runner import (
    AgentCaseFactory,
    _agent_trace_signature,
    begin_window,
    confirmed,
    episode_agent,
    initial_model,
    policy_threshold,
    start_session,
    verify_memory_scope,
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


def _compare_optional_float(recorded, measured, label: str) -> None:
    if recorded is None and measured is None:
        return
    if (
        recorded is None
        or measured is None
        or not np.isclose(recorded, measured, rtol=1e-6, atol=1e-8)
    ):
        raise ValueError(f"recorded {label} differs from audited measurement")


def audit_agent(plan, bank, data, run, run_path, *, include_evidence=False):
    """零密钥离线复算 Agent 轨迹：在 :memory: SQLite 重演准入、测量、账单与完整工具调用。"""
    if run.get("agent_trace_schema") != 1:
        raise ValueError("unsupported Agent trace schema")
    kind = run.get("policy")
    if kind not in AGENT_POLICIES:
        raise ValueError(f"unexpected policy for agent audit: {kind}")
    pid = digest(plan)
    vid = versions(bank)
    if (
        run["threshold"]
        != policy_threshold(kind, run["threshold"], run["mask_intervals"], plan["suite"])
        or run["plan"] != pid
        or run["versions"] != vid
        or run["inputs"] != data.fingerprints
        or len(run["cases"]) != len(plan["cases"])
    ):
        raise ValueError("agent run does not match complete plan, inputs or bank")

    budget = BudgetConfig(**run["budget"])
    token_field = run.get("token_field", "max_tokens")
    skills_index = run.get("skills_index", [])
    skills_digest = run.get("skills_digest")
    mem_id = run.get("memory_snapshot_id")
    mem_sha = run.get("memory_snapshot_sha256")
    memory_as_of = run["memory_as_of"]

    trace_cases = None
    if kind.startswith("llm-agent-"):
        trace_path = run_path.parent / run["trace_path"]
        stored = read_json(trace_path)
        if stored.get("schema") != 1:
            raise ValueError("unsupported agent trace file schema")
        expected_sig = _agent_trace_signature(
            pid,
            vid,
            data.fingerprints,
            skills_digest=skills_digest,
            memory_sha=mem_sha,
            memory_as_of=memory_as_of,
            token_field=token_field,
            budget=budget,
        )
        if (
            digest(stored) != run["trace_digest"]
            or stored.get("signature") != expected_sig
            or stored.get("model") != run.get("model")
            or stored.get("token_field") != token_field
            or stored.get("memory_as_of") != memory_as_of
        ):
            raise ValueError("agent run and trace metadata or digest differ")
        trace_cases = stored["cases"]
    else:
        stored = run
        trace_cases = {c["id"]: c.get("model_steps", []) for c in run["cases"]}

    skills = SkillManifest.from_frozen(stored["skills"])
    memory = MemorySnapshot.from_dict(stored["memory"]) if stored["memory"] else None
    if (skills_index != skills.index_summaries() or skills_digest != skills.manifest_digest()
            or mem_id != (memory.snapshot_id if memory else None)
            or mem_sha != (memory.snapshot_sha256 if memory else None)
            or set(trace_cases) != {case["id"] for case in plan["cases"]}):
        raise ValueError("agent trace resources or case set do not match run metadata")
    verify_memory_scope(plan, memory)

    factory = AgentCaseFactory(
        plan=plan,
        bank=bank,
        kind=kind,
        threshold=run["threshold"],
        budget=budget,
        token_field=token_field,
        state_dir=None,
        skills=skills,
        memory=memory,
        trace_cases=trace_cases,
        in_memory=True,
        memory_as_of=memory_as_of,
    )

    audited = []
    for case, expected in zip(plan["cases"], run["cases"], strict=True):
        repeated = episode_agent(bank, data, plan, case, factory, include_evidence=include_evidence)
        if (repeated["id"], repeated["initial"], repeated["condition"]) != (
            expected["id"],
            expected["initial"],
            expected["condition"],
        ):
            raise ValueError("wrong agent case identity or initial model")
        if len(repeated["stations"]) != len(expected["stations"]):
            raise ValueError("agent station count mismatch")

        for st_rep, st_exp in zip(repeated["stations"], expected["stations"], strict=True):
            for field in ("parcel", "cap", "pair", "distance", "entry", "active", "exit"):
                if st_rep[field] != st_exp[field]:
                    raise ValueError(f"agent station field '{field}' mismatch")
            windows = plan["parcels"][st_rep["parcel"]]["windows"]
            if len(st_rep["events"]) != len(st_exp["events"]) or len(st_rep["events"]) != len(
                windows
            ):
                raise ValueError("agent window event count mismatch")

            for rows, ev_rep, ev_exp in zip(
                windows, st_rep["events"], st_exp["events"], strict=True
            ):
                exact_keys = (
                    "index",
                    "region",
                    "active",
                    "generation",
                    "peer",
                    "purpose",
                    "reason",
                    "trigger",
                    "ack",
                    "prepared",
                    "decision",
                    "confirmed",
                    "monitor_requested",
                    "service_bits",
                    "shadow_bits",
                    "pilot_symbols",
                    "monitor_pilot_symbols",
                    "stale_reports_dropped",
                    "max_service_bits",
                    "max_pair_bits",
                )
                for key in exact_keys:
                    if ev_rep.get(key) != ev_exp.get(key):
                        raise ValueError(
                            f"agent event field '{key}' mismatch at window {ev_rep['index']}"
                        )
                if ev_rep.get("spatial_blocks") != ev_exp.get("spatial_blocks"):
                    raise ValueError("agent spatial_blocks mismatch")
                _compare_optional_float(ev_exp.get("low"), ev_rep.get("low"), "low")
                _compare_optional_float(ev_exp.get("high"), ev_rep.get("high"), "high")
                _compare_optional_float(
                    ev_exp.get("service_quality"),
                    ev_rep.get("service_quality"),
                    "service_quality",
                )
                # 显式账单守恒检查：无配对时零影子反馈；监测窗按 N*8*4 计费，非监测窗为零
                if ev_exp["peer"] is None:
                    if (
                        ev_exp["shadow_bits"] != 0
                        or ev_exp["max_pair_bits"] != 0
                        or ev_exp["pilot_symbols"] != 0
                    ):
                        raise ValueError("non-zero paired bill on service-only window")
                expected_mon_pilots = len(rows) * 8 * 4 if ev_exp["monitor_requested"] else 0
                if ev_exp["monitor_pilot_symbols"] != expected_mon_pilots:
                    raise ValueError("monitor_pilot_symbols differs from frozen pilot schedule")

        rep_steps = repeated["model_steps"]
        exp_steps = expected.get("model_steps", [])
        if len(rep_steps) != len(exp_steps):
            raise ValueError("agent model_steps count mismatch")
        if rep_steps != exp_steps:
            raise ValueError("agent model steps differ from offline recomputation")
        if include_evidence:
            protocol = measurement_protocol_digest(Rules(probe_windows=case["quota"]))
            evidence = {row["window_id"]: row for row in repeated["evidence"]}
            for station in repeated["stations"]:
                for event in station["events"]:
                    if event["purpose"] == "validate":
                        row = evidence[event["index"]]
                        audited.append(dict(
                            **row, parcel=station["parcel"], measurement_protocol_sha256=protocol,
                            budget_tier=make_budget_tier(station["cap"], station["pair"]),
                            source_id=f"{pid}:{row['evidence_id']}",
                        ))

    factory.verify_trace_fully_consumed()
    return audited
