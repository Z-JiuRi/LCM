"""在线执行器只读取公共计划和 A–C 的 CSI。"""

import math
import os
import time
from dataclasses import asdict, replace
from pathlib import Path

import numpy as np

from ..agent.contracts import BudgetConfig, ScheduledWindow, WindowKey
from ..agent.csi_tools import build_csi_tool_registry
from ..agent.memory import MemorySnapshot, memory_date
from ..agent.model import AgentEndpointConfig
from ..agent.replay_driver import run_window
from ..agent.runtime import AgentRuntime
from ..agent.skills import SkillManifest
from ..agent.storage import RuntimeStore
from ..agent.trace import (
    LiveClock,
    TraceClock,
    TraceReader,
    TraceToolReads,
    export_step_records,
    frequency_grid_digest,
    measurement_protocol_digest,
)
from ..engine.session import Rules, Session
from ..env.measurement import derive_seed
from ..env.replay import ReplayRadio, WindowInputAdapter
from ..policies.llm import DEFAULT_ENV
from ..policies.rule_agent import RuleThresholds
from .artifacts import digest, read_json, write_json
from .plan import FALLBACK
from .policy import (
    POLICIES,
    Policy,
    is_agent_policy,
    make_agent_decider,
    make_tape,
    model_card,
)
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


def iter_frozen_case_windows(plan, case, data, *, deadline_ms: int = 60000):
    """按冻结基准计划为单个 case 生成 (visit, station, step, ScheduledWindow, Adapter)。"""
    session_id = f"case:{case['id']}"
    thread_id = f"thread:{case['id']}"
    window_idx = 0
    for visit, station in enumerate(case["stations"], 1):
        parcel = station["parcel"]
        windows = plan["parcels"][parcel]["windows"]
        for step, indices in enumerate(windows, 1):
            window_idx += 1
            last = step == len(windows)
            scheduled = ScheduledWindow(
                key=WindowKey(session_id=session_id, window_id=window_idx),
                thread_id=thread_id,
                open_event_id=f"{case['id']}:open:{window_idx}",
                settlement_id=f"{case['id']}:settle:{window_idx}",
                region_key=f"region-{visit}",
                cap_bits=station["cap"],
                pair_cap_bits=station["pair"],
                drop_ack=(step == station["drop_ack"]),
                link_bad=False,
                delayed=(step == station["late_report"]),
                allow_probe=not last,
                allow_monitor=not last,
                row_count=len(indices),
                deadline_ms=deadline_ms,
            )
            adapter = WindowInputAdapter(
                parcel=parcel,
                delayed=(step == station["late_report"]),
                cap_bits=station["cap"],
                pair_cap_bits=station["pair"],
                data=data,
                local_rows=tuple(indices),
            )
            yield visit, station, step, scheduled, adapter


class _AgentCaseHandle:
    def __init__(
        self,
        *,
        case,
        initial: str,
        store: RuntimeStore,
        radio: ReplayRadio,
        runtime: AgentRuntime,
        model,
        reader: TraceReader | None,
    ):
        self.case = case
        self.initial = initial
        self.store = store
        self.radio = radio
        self.runtime = runtime
        self.model = model
        self.reader = reader
        self.session_id = f"case:{case['id']}"
        self.thread_id = f"thread:{case['id']}"

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if hasattr(self.model, "close"):
            self.model.close()
        self.store.close()


class AgentCaseFactory:
    """为每个 case 创建完全隔离的 SQLite 状态库、传输客户端、时钟与运行时。"""

    def __init__(
        self,
        *,
        plan,
        bank,
        kind: str,
        threshold: float | None,
        budget: BudgetConfig,
        token_field: str,
        state_dir: Path | None,
        resume: bool = False,
        endpoint: AgentEndpointConfig | None = None,
        skills: SkillManifest | None = None,
        memory: MemorySnapshot | None = None,
        trace_cases: dict[str, list[dict]] | None = None,
        client_factory=None,
        input_signature=None,
        memory_as_of=None,
        in_memory: bool = False,
    ):
        self.plan = plan
        self.plan_id = digest(plan)
        self.bank = bank
        self.kind = kind
        self.threshold = threshold
        self.budget = budget
        self.token_field = token_field
        self.state_dir = state_dir
        self.resume = resume
        self.endpoint = endpoint
        self.skills = skills
        self.memory = memory
        self.trace_cases = trace_cases
        self.client_factory = client_factory
        self.in_memory = in_memory
        self.input_signature = input_signature
        self.memory_as_of = memory_as_of
        self.grid_sha = frequency_grid_digest(bank.frequency_grid_hz)
        self.readers: list[TraceReader] = []
        self.tools = build_csi_tool_registry()

    def open_case(self, case) -> _AgentCaseHandle:
        case_id = case["id"]
        initial = initial_model(case, self.plan, self.bank)
        rules = Rules(probe_windows=case["quota"])
        proto_sha = measurement_protocol_digest(rules, input_noise=0.01, pilot_noise=0.1)
        session_id = f"case:{case_id}"
        db_path: Path | str
        if self.in_memory:
            db_path = ":memory:"
        else:
            assert self.state_dir is not None
            db_path = self.state_dir / f"{case_id}.sqlite"
        already_exists = not self.in_memory and Path(db_path).exists()
        if already_exists and not self.resume:
            raise FileExistsError(db_path)

        store = RuntimeStore(
            db_path,
            profiles=self.bank.profiles,
            fallback=FALLBACK,
            supported=self.bank.profiles,
            rules=rules,
        )
        skills_digest = (
            self.skills.manifest_digest() if isinstance(self.skills, SkillManifest) else None
        )
        mem_sha = self.memory.snapshot_sha256 if isinstance(self.memory, MemorySnapshot) else None
        case_meta = {
            "schema_version": 1,
            "suite": self.plan["suite"],
            "plan": self.plan_id,
            "inputs": self.input_signature,
            "versions": versions(self.bank),
            "budget": asdict(self.budget),
            "endpoint": self.endpoint.identity() if self.endpoint else None,
            "case_id": case_id,
            "policy": self.kind,
            "threshold": self.threshold,
            "initial": initial,
            "frequency_grid_sha256": self.grid_sha,
            "measurement_protocol_sha256": proto_sha,
            "skills_digest": skills_digest,
            "memory_snapshot_id": self.memory.snapshot_id if self.memory else None,
            "memory_as_of": self.memory_as_of,
            "memory_snapshot_sha256": mem_sha,
            "token_field": self.token_field,
        }
        try:
            store.init_meta(case_meta, resume=already_exists)
        except BaseException:
            store.close()
            raise

        init_session = Session(
            self.bank.profiles,
            FALLBACK,
            self.bank.profiles,
            rules,
            adaptive=True,
            session_id=session_id,
            monitor_pilot_budget=self.budget.monitor_pilot_budget,
        )
        init_session._activate(initial)
        store.init_session(init_session)

        reader: TraceReader | None = None
        replay_reads = None
        clock = LiveClock()
        if self.kind == "llm-agent-replay" or (
            self.in_memory and self.kind.startswith("llm-agent-")
        ):
            assert self.trace_cases is not None
            if case_id not in self.trace_cases:
                raise ValueError(f"missing agent trace for case {case_id}")
            reader = TraceReader(self.trace_cases[case_id], token_field=self.token_field)
            self.readers.append(reader)
            replay_reads = TraceToolReads(reader)
            clock = TraceClock(reader.admission_times)
            model = make_agent_decider("llm-agent-replay", case_id, trace_reader=reader)
            model_kind = "provider"
        elif self.kind == "rule-agent":
            thresholds = RuleThresholds(
                nmse_gap_db=0.5 if self.threshold is None else float(self.threshold)
            )
            if self.in_memory and self.trace_cases is not None and case_id in self.trace_cases:
                recorded = self.trace_cases[case_id]
                reader = TraceReader(recorded, token_field=self.token_field)
                clock = TraceClock(
                    reader.admission_times,
                    cutoff_steps={
                        (step["window_id"], step["step"]) for step in recorded
                        if step["status"] == "window_deadline_exceeded"
                    },
                )
            model = make_agent_decider("rule-agent", case_id, thresholds=thresholds)
            model_kind = "rule"
        else:
            model = make_agent_decider(
                "llm-agent-live",
                case_id,
                endpoint=self.endpoint,
                client_factory=self.client_factory,
            )
            model_kind = "provider"

        runtime = AgentRuntime(
            store=store,
            model=model,
            tools=self.tools,
            clock=clock,
            budget=self.budget,
            skills=self.skills,
            memory_snapshot=self.memory,
            token_field=self.token_field,
            frequency_grid_sha256=self.grid_sha,
            measurement_protocol_sha256=proto_sha,
            replay_reads=replay_reads,
            model_kind=model_kind,
        )
        radio = ReplayRadio(self.bank, self.plan["seed"], 0.01, 0.1)
        return _AgentCaseHandle(
            case=case,
            initial=initial,
            store=store,
            radio=radio,
            runtime=runtime,
            model=model,
            reader=reader,
        )

    def verify_trace_fully_consumed(self) -> None:
        for reader in self.readers:
            reader.verify_fully_consumed()


def episode_agent(bank, data, plan, case, factory: AgentCaseFactory, *, include_evidence=False):
    """在独立运行时和独立 SQLite 中执行单个 benchmark case。"""
    with factory.open_case(case) as handle:
        stations_by_visit: dict[int, dict] = {}
        station_order: list[int] = []
        for visit, station, _step, scheduled, adapter in iter_frozen_case_windows(
            plan, case, data, deadline_ms=factory.budget.window_deadline_ms
        ):
            if visit not in stations_by_visit:
                station_order.append(visit)
                stations_by_visit[visit] = {
                    "station": station,
                    "events": [],
                }
            settled = run_window(handle.runtime, handle.store, handle.radio, scheduled, adapter)
            pub = settled.public_record
            plan_obj = handle.store.current_view(scheduled.key).plan
            win = plan_obj.window
            ev = dict(
                **asdict(win),
                ack=pub.get("ack"),
                prepared=settled.ticket,
                decision=settled.decision,
                confirmed=settled.confirmed_active,
                service_bits=pub["service_bits"],
                shadow_bits=pub["shadow_bits"],
                pilot_symbols=pub["pilot_symbols"],
                monitor_pilot_symbols=pub["monitor_pilot_symbols"],
                monitor_requested=bool(pub["monitor_requested"]),
                stale_reports_dropped=pub["stale_reports_dropped"],
                max_service_bits=pub["max_service_bits"],
                max_pair_bits=pub["max_pair_bits"],
                low=pub["gain_low"],
                high=pub["gain_high"],
            )
            if pub.get("spatial_blocks") is not None:
                ev["spatial_blocks"] = pub["spatial_blocks"]
            if pub.get("monitor_quality") is not None:
                ev["service_quality"] = pub["monitor_quality"]
            stations_by_visit[visit]["events"].append(ev)

        final_session = handle.store.load_session_snapshot(handle.session_id)
        if final_session.pending or final_session.previous:
            raise RuntimeError("station terminated before settlement")

        results = []
        prev_exit = handle.initial
        for visit in station_order:
            st = stations_by_visit[visit]["station"]
            evs = stations_by_visit[visit]["events"]
            station_exit = evs[-1]["confirmed"]
            results.append(
                dict(
                    parcel=st["parcel"],
                    cap=st["cap"],
                    pair=st["pair"],
                    distance=st["distance"],
                    entry=prev_exit,
                    active=evs[0]["active"],
                    exit=station_exit,
                    events=evs,
                )
            )
            prev_exit = station_exit

        model_steps = export_step_records(handle.store.all_model_steps(handle.thread_id))
        result = dict(
            id=case["id"],
            condition=case["condition"],
            initial=handle.initial,
            stations=results,
            calls=[],
            model_steps=model_steps,
        )
        if include_evidence:
            result["evidence"] = handle.store.all_thread_evidence(handle.thread_id)
        return result


def policy_threshold(kind, threshold, mask, suite):
    if kind not in POLICIES or type(mask) is not bool:
        raise ValueError("invalid policy or interval mask")
    if mask and is_agent_policy(kind):
        raise ValueError("interval masking is only for legacy policies")
    if mask and suite != "dev":
        raise ValueError("interval masking is a development ablation")
    if kind in ("rule-hold", "rule-agent"):
        threshold = 0.5 if threshold is None else threshold
        if (
            isinstance(threshold, bool)
            or not isinstance(threshold, (float, int))
            or not math.isfinite(threshold)
            or threshold < 0
        ):
            raise ValueError(f"{kind} requires a finite nonnegative threshold")
    elif threshold is not None:
        raise ValueError("--threshold is only used by rule-hold or rule-agent")
    return threshold


def _agent_trace_signature(
    plan_id, vid, inputs, *, skills_digest, memory_sha, memory_as_of, token_field, budget
):
    return digest(
        dict(
            schema=1,
            plan=plan_id,
            versions=vid,
            inputs=inputs,
            skills_digest=skills_digest,
            memory_sha=memory_sha,
            memory_as_of=memory_as_of,
            token_field=token_field,
            budget=asdict(budget),
        )
    )


def verify_memory_scope(plan, memory):
    if memory is None or plan["suite"] == "dev":
        return
    evaluated = {station["parcel"] for case in plan["cases"] for station in case["stations"]}
    for entry in memory.entries:
        if not entry.source_parcels or evaluated.intersection(entry.source_parcels):
            raise ValueError("memory must have provenance disjoint from evaluation parcels")


def _run_agent_benchmark(
    plan_dir,
    bank,
    kind,
    out,
    *,
    threshold,
    label,
    trace,
    env,
    mask,
    agent_state,
    resume_agent,
    memory_snapshot,
    skills_dir,
    budget,
    client_factory,
):
    if trace is not None and not kind.startswith("llm-agent-"):
        raise ValueError("unexpected --trace option for rule-agent")
    if env is not None and kind != "llm-agent-live":
        raise ValueError("unexpected --env-file option")
    if resume_agent and agent_state is None:
        raise ValueError("--resume-agent requires --agent-state")

    trace = Path(trace) if trace else out.with_suffix(".trace.json")
    if kind.startswith("llm-agent-") and trace.resolve() == out.resolve():
        raise ValueError("trace and output collide")
    if kind == "llm-agent-live" and trace.exists() and not resume_agent:
        raise FileExistsError(trace)

    state_dir = Path(agent_state) if agent_state is not None else out.with_suffix(".agent_state")
    if state_dir.resolve() == out.resolve():
        raise ValueError("agent state directory collides with output")
    if state_dir.resolve() == trace.resolve():
        raise ValueError("agent state directory collides with trace")
    if resume_agent and not state_dir.exists():
        raise FileNotFoundError(state_dir)
    if not resume_agent and agent_state is not None and state_dir.exists():
        raise FileExistsError(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)

    plan = read_json(Path(plan_dir) / "plan.json")
    threshold = policy_threshold(kind, threshold, mask, plan["suite"])
    pid = digest(plan)
    data = Data(plan, bank)
    vid = versions(bank)
    budget = budget or BudgetConfig()

    endpoint = None
    trace_cases = None
    state_manifest = state_dir / "state.json"
    memory_as_of = read_json(state_manifest)["memory_as_of"] if resume_agent else memory_date()
    model_name = "rule-agent"
    token_field = "max_tokens"

    if kind != "llm-agent-replay":
        skills = SkillManifest.from_frozen(SkillManifest.discover(skills_dir).freeze())
        memory = MemorySnapshot.load(memory_snapshot) if memory_snapshot else None

    if kind == "llm-agent-live":
        if client_factory is None:
            endpoint = AgentEndpointConfig.read(env or DEFAULT_ENV)
            model_name = endpoint.model
            token_field = endpoint.token_field
        else:
            model_name = "mock-llm-agent"
    elif kind == "llm-agent-replay":
        stored = read_json(trace)
        if stored.get("schema") != 1:
            raise ValueError("unsupported agent trace schema")
        model_name = stored["model"]
        token_field = stored.get("token_field", "max_tokens")
        memory_as_of = stored["memory_as_of"]
        if memory_snapshot is not None or skills_dir is not None:
            raise ValueError("replay uses frozen skills and memory from its trace")
        skills = SkillManifest.from_frozen(stored["skills"])
        memory = MemorySnapshot.from_dict(stored["memory"]) if stored["memory"] else None
        if "budget" in stored:
            budget = BudgetConfig(**stored["budget"])
        expected_sig = _agent_trace_signature(
            pid,
            vid,
            data.fingerprints,
            skills_digest=skills.manifest_digest(),
            memory_sha=memory.snapshot_sha256 if memory else None,
            memory_as_of=memory_as_of,
            token_field=token_field,
            budget=budget,
        )
        if stored.get("signature") != expected_sig:
            raise ValueError("incompatible agent benchmark trace")
        trace_cases = stored["cases"]

    verify_memory_scope(plan, memory)
    skills_index = skills.index_summaries()
    skills_digest = skills.manifest_digest()
    mem_id = memory.snapshot_id if memory else None
    mem_sha = memory.snapshot_sha256 if memory else None
    frozen_skills = skills.freeze()
    frozen_memory = memory.to_dict() if memory else None
    state_info = dict(
        memory_as_of=memory_as_of, plan=pid, versions=vid, inputs=data.fingerprints,
        policy=kind, threshold=threshold, budget=asdict(budget), skills=skills_digest,
        memory=mem_sha, token_field=token_field,
        endpoint=endpoint.identity() if endpoint else None,
        trace=digest(stored) if kind == "llm-agent-replay" else None,
    )
    if resume_agent:
        if read_json(state_manifest) != state_info:
            raise ValueError("runtime state metadata mismatch on resume")
    else:
        write_json(state_manifest, state_info)

    factory = AgentCaseFactory(
        plan=plan,
        bank=bank,
        kind=kind,
        threshold=threshold,
        budget=budget,
        token_field=token_field,
        state_dir=state_dir,
        resume=resume_agent,
        endpoint=endpoint,
        skills=skills,
        memory=memory,
        trace_cases=trace_cases,
        client_factory=client_factory,
        input_signature=data.fingerprints,
        memory_as_of=memory_as_of,
    )

    start = time.monotonic()
    results = [episode_agent(bank, data, plan, case, factory) for case in plan["cases"]]
    factory.verify_trace_fully_consumed()

    result = dict(
        agent_trace_schema=1,
        plan=pid,
        versions=vid,
        inputs=data.fingerprints,
        policy=kind,
        label=label or kind,
        threshold=threshold,
        mask_intervals=mask,
        model=model_name,
        token_field=token_field,
        skills_digest=skills_digest,
        skills_index=skills_index,
        memory_snapshot_id=mem_id,
        memory_snapshot_sha256=mem_sha,
        memory_as_of=memory_as_of,
        budget=asdict(budget),
        cases=results,
        seconds=time.monotonic() - start,
    )
    if kind == "rule-agent":
        result.update(skills=frozen_skills, memory=frozen_memory)

    trace_created = False
    if kind.startswith("llm-agent-"):
        sig = _agent_trace_signature(
            pid,
            vid,
            data.fingerprints,
            skills_digest=skills.manifest_digest(),
            memory_sha=memory.snapshot_sha256 if memory else None,
            memory_as_of=memory_as_of,
            token_field=token_field,
            budget=budget,
        )
        stored_trace = {
            "schema": 1,
            "signature": sig,
            "model": model_name,
            "token_field": token_field,
            "skills_digest": skills_digest,
            "skills_index": skills_index,
            "skills": frozen_skills,
            "memory": frozen_memory,
            "memory_snapshot_id": mem_id,
            "memory_snapshot_sha256": mem_sha,
            "memory_as_of": memory_as_of,
            "budget": asdict(budget),
            "cases": {c["id"]: c["model_steps"] for c in results},
        }
        result.update(
            trace_digest=digest(stored_trace),
            trace_path=os.path.relpath(trace.resolve(), out.resolve().parent),
        )
        if kind == "llm-agent-live" and not trace.exists():
            write_json(trace, stored_trace)
            trace_created = True
        elif stored_trace != (stored if kind == "llm-agent-replay" else read_json(trace)):
            raise ValueError("existing benchmark trace differs from recomputation")

    try:
        write_json(out, result)
    except BaseException:
        if trace_created:
            trace.unlink(missing_ok=True)
        raise
    return result


def run(
    plan_dir,
    bank,
    kind,
    out,
    *,
    threshold=None,
    label=None,
    trace=None,
    env=None,
    mask=False,
    agent_state=None,
    resume_agent=False,
    memory_snapshot=None,
    skills_dir=None,
    budget=None,
    client_factory=None,
):
    out = Path(out)
    if out.exists():
        raise FileExistsError(out)
    if is_agent_policy(kind):
        return _run_agent_benchmark(
            plan_dir,
            bank,
            kind,
            out,
            threshold=threshold,
            label=label,
            trace=trace,
            env=env,
            mask=mask,
            agent_state=agent_state,
            resume_agent=resume_agent,
            memory_snapshot=memory_snapshot,
            skills_dir=skills_dir,
            budget=budget,
            client_factory=client_factory,
        )

    agent_options = (agent_state, memory_snapshot, skills_dir, budget, client_factory)
    if resume_agent or any(option is not None for option in agent_options):
        raise ValueError("Agent options apply only to Agent policies")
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
