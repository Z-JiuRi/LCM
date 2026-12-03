"""Agent 在本地窗口回放和 benchmark 中的接线。"""

from contextlib import contextmanager
import os
from pathlib import Path
import time

import numpy as np

from ..benchmark.artifacts import digest, file_digest, read_json, write_json
from ..engine.session import Rules
from ..env.replay import ReplayRadio, Segment, _samples
from ..policies.llm import Config, DEFAULT_ENV
from .engine import AgentSession
from .memory import skills, snapshot
from .model import NativeClient, RecordedClient, RuleClient
from .runtime import DEFAULT_LIMITS, Runtime, Schedule
from .storage import Journal


AGENT_POLICIES = ("rule-agent", "llm-agent-live", "llm-agent-replay")


def version_ids(bank):
    return {name: profile.identity for name, profile in bank.profiles.items()}


def settings(monitor_budget=4096, token_field="max_tokens"):
    if type(monitor_budget) is not int or monitor_budget < 0:
        raise ValueError("监测预算必须为非负整数")
    if token_field not in ("max_tokens", "max_completion_tokens"):
        raise ValueError("不支持的输出配额字段")
    return dict(DEFAULT_LIMITS, monitor_budget=monitor_budget, token_field=token_field)


def scope_for(bank, noise, domain):
    return digest(dict(grid=list(bank.frequency_grid_hz), noise=list(noise), domain=domain,
                       measurement="unit-rms/mrt/25m-paired-v1", objective="upgrade"))


def setup(kind, trace, env, memory, options):
    if kind not in AGENT_POLICIES:
        raise ValueError("未知 Agent 策略")
    if env is not None and kind != "llm-agent-live":
        raise ValueError("只有在线 Agent 可用 --env-file")
    if kind == "llm-agent-replay":
        if trace is None or memory is not None:
            raise ValueError("离线 Agent 必须使用录制及其冻结记忆")
        tape = read_json(trace)
        if tape.get("schema") != 1:
            raise ValueError("不支持的 Agent 录制")
        return tape, None
    config = Config.read(env or DEFAULT_ENV) if kind == "llm-agent-live" else None
    return dict(schema=1, policy=kind, settings=options, skills=skills(),
                memory=snapshot(memory), cases={}), config


def model_for(tape, kind, config, case):
    if kind == "llm-agent-replay":
        if tape["policy"] == "rule-agent":
            return RuleClient()
        entry = tape["cases"][case]
        return RecordedClient(entry["identity"], entry["records"])
    if kind == "llm-agent-live":
        return NativeClient(config, tape["settings"]["token_field"])
    return RuleClient()


@contextmanager
def create_runtime(*, bank, tape, kind, config, case, seed, rules, fallback, supported,
                   initial, noise, scope, state=None, resume=False):
    model = model_for(tape, kind, config, case)
    frozen = tape["settings"]
    signature = dict(
        case=case, bank=version_ids(bank), rules=vars(rules), initial=initial,
        fallback=fallback, supported=sorted(supported), seed=seed, noise=noise,
        model=model.identity, mode=kind, scope=scope, settings=frozen, memory=digest(tape["memory"]),
        skills=digest(tape["skills"]), input=tape["input"],
    )
    journal = Journal(state or ":memory:", signature, resume=resume)

    def make_session():
        new = AgentSession(bank.profiles, fallback, supported, rules, frozen["monitor_budget"])
        if initial is not None:
            new._activate(initial)
        return new

    try:
        runtime = Runtime(journal, make_session, ReplayRadio(bank, seed, *noise), model,
                          tape["skills"], tape["memory"], scope,
                          {key: frozen[key] for key in DEFAULT_LIMITS})
        yield runtime
        recorded = dict(identity=model.identity, records=runtime.trace(),
                        evidence=journal.evidence(1 << 32))
        if kind == "llm-agent-replay":
            if recorded != tape["cases"][case]:
                raise ValueError("离线复算的 Agent 子步或证据不匹配")
        else:
            tape["cases"][case] = recorded
    finally:
        journal.close()


def case_state(directory, index):
    if directory is None:
        return None
    folder = Path(directory)
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"case-{index:04}.sqlite"


def check_tape(tape, kind, identity):
    if kind == "llm-agent-replay":
        if tape["input"] != identity:
            raise ValueError("Agent 录制与当前计划、模型或输入不同")
    else:
        tape["input"] = identity


def ensure_paths(out, trace, state, kind, resume):
    out = Path(out)
    if out.exists():
        raise FileExistsError(out)
    if trace is not None and Path(trace).resolve() == out.resolve():
        raise ValueError("轨迹和结果路径冲突")
    if state is not None and Path(state).resolve() in {
        out.resolve(), Path(trace).resolve() if trace else out.resolve()
    }:
        raise ValueError("Agent 状态目录须与输出及轨迹不同")
    if resume and state is None:
        raise ValueError("--resume-agent 需要 --agent-state")
    if kind != "llm-agent-replay" and trace is not None and Path(trace).exists() and not resume:
        raise FileExistsError(trace)


def save_trace(trace, tape):
    if not Path(trace).exists():
        write_json(trace, tape)
    elif read_json(trace) != tape:
        raise ValueError("恢复轨迹与先前的导出冲突")


def run_scenario(bank, base, scenario, kind, *, env, trace, state, resume, memory, options):
    tape, config = setup(kind, trace, env, memory, options)
    seed = scenario.get("seed", 42)
    fallback = scenario["fallback"]
    supported = scenario.get("supported") or bank.profiles.keys()
    rules = Rules(**(scenario.get("rules") or {}))
    noise = [scenario.get("input_noise", 0.01), scenario.get("pilot_noise", 0.1)]
    size = scenario.get("window_size", 16)
    if (type(size) is not int or size <= 0 or type(seed) is not int or seed < 0
            or not np.isfinite(noise).all() or noise[0] < 0 or noise[1] <= 0):
        raise ValueError("无效回放参数")
    segments = [Segment(**seg) for seg in scenario["segments"]]
    if not segments:
        raise ValueError("回放需要至少一个地块")
    card = bank.profiles[fallback]
    # 同一侧车和输入窗口必须可验证，避免从旧状态续跑时换掉底层观测。
    inputs = []
    for seg in segments:
        parcel_path = (base / seg.csi).resolve()
        files = [parcel_path, parcel_path.with_name("ue.npz")]
        inputs.append([file_digest(file) for file in files])
    identity = dict(kind="scenario", scenario=digest(scenario), inputs=inputs, versions=version_ids(bank))
    check_tape(tape, kind, identity)
    scope = scope_for(bank, noise, "scenario")
    events, private_scores = [], []
    previous_region = None
    with create_runtime(
        bank=bank, tape=tape, kind=kind, config=config, case="scenario", seed=seed, rules=rules,
        fallback=fallback, supported=supported, initial=None, noise=noise, scope=scope,
        state=case_state(state, 0), resume=resume,
    ) as runtime:
        for index, (seg, region, rows, clean, delays, pos) in enumerate(
            _samples(segments, base, size, seed, card), 1
        ):
            if previous_region != region:
                region_label = f"region-{index}"
            previous_region = region
            schedule = Schedule(index, region_label, seg.cap_bits, seg.pair_cap_bits, len(rows),
                                seg.ack, seg.link_bad, seg.deliver_delayed_report)
            result = runtime.run(schedule, region, (clean, rows, delays, pos))
            events.append(result["event"])
            if result["private_nmse"] is not None:
                private_scores.append(dict(window=index, profile=result["event"]["active"],
                                           nmse_linear=result["private_nmse"]))
        last = runtime.journal.window(len(events))
    if kind != "llm-agent-replay":
        save_trace(trace, tape)
    return dict(events=events, private_scores=private_scores, final_active=last["state"]["active"],
                pending=last["state"]["pending"], profile_versions=version_ids(bank),
                settings=dict(policy=kind, agent=tape["settings"], trace_digest=digest(tape)))


def episode_agent(bank, data, plan, case, kind, tape, config, *, state=None, resume=False):
    from ..benchmark.runner import initial_model
    from ..benchmark.plan import FALLBACK

    initial = initial_model(case, plan, bank)
    rules = Rules(probe_windows=case["quota"])
    noise = [0.01, 0.1]
    index = 0
    stations = []
    prior = initial
    scope = scope_for(bank, noise, "benchmark")
    with create_runtime(
        bank=bank, tape=tape, kind=kind, config=config, case=str(case["id"]),
        seed=plan["seed"], rules=rules, fallback=FALLBACK, supported=bank.profiles,
        initial=initial, noise=noise, scope=scope, state=state, resume=resume,
    ) as runtime:
        for visit, station in enumerate(case["stations"], 1):
            parcel = station["parcel"]
            windows = plan["parcels"][parcel]["windows"]
            events = []
            for step, indices in enumerate(windows, 1):
                index += 1
                schedule = Schedule(index, f"region-{visit}", station["cap"], station["pair"],
                                    len(indices), ack=step != station["drop_ack"],
                                    delayed=step == station["late_report"],
                                    allow_probe=step < len(windows))
                result = runtime.run(schedule, parcel, data.get(parcel, indices))
                event = result["event"]
                if event["active"] is None:
                    raise ValueError("benchmark 窗口没有可用服务版本")
                events.append(event)
            if runtime.journal.window(index)["state"]["pending"] is not None:
                raise ValueError("本站结束时有未结算切换")
            last = events[-1]["confirmed"]
            stations.append(dict(
                parcel=parcel, cap=station["cap"], pair=station["pair"],
                distance=station["distance"], entry=prior, active=events[0]["active"],
                exit=last, events=events,
            ))
            prior = last
        model_steps = runtime.trace()
    return dict(id=case["id"], condition=case["condition"], initial=initial, stations=stations,
                calls=[], model_steps=model_steps)


def benchmark_identity(plan, data, bank):
    from ..benchmark.runner import versions

    return dict(kind="benchmark", plan=digest(plan), versions=versions(bank), inputs=data.fingerprints)


def run_benchmark(plan_dir, bank, kind, out, *, label, trace, env, mask, threshold,
                  state, resume, memory, options):
    from ..benchmark.radio import Data

    if mask or threshold is not None:
        raise ValueError("Agent 策略使用统一工具和默认控制门槛")
    out = Path(out)
    trace = Path(trace) if trace else out.with_suffix(".agent-trace.json")
    ensure_paths(out, trace, state, kind, resume)
    plan = read_json(Path(plan_dir) / "plan.json")
    data = Data(plan, bank)
    identity = benchmark_identity(plan, data, bank)
    tape, config = setup(kind, trace, env, memory, options)
    check_tape(tape, kind, identity)
    verify_memory_scope(plan, tape["memory"])
    started = time.monotonic()
    cases = [episode_agent(bank, data, plan, case, kind, tape, config,
                           state=case_state(state, i), resume=resume)
             for i, case in enumerate(plan["cases"])]
    if set(tape["cases"]) != {str(case["id"]) for case in plan["cases"]}:
        raise ValueError("录制未覆盖恰好所有题目")
    if kind != "llm-agent-replay":
        save_trace(trace, tape)
    result = dict(
        plan=identity["plan"], versions=identity["versions"], inputs=identity["inputs"],
        policy=kind, label=label or kind, threshold=None, mask_intervals=False, cases=cases,
        seconds=time.monotonic() - started, agent_trace_schema=1,
        trace_digest=digest(tape), trace_path=os.path.relpath(trace.resolve(), out.resolve().parent),
        model=next(iter(tape["cases"].values()))["identity"]["model"],
    )
    write_json(out, result)
    return result


def verify_memory_scope(plan, memory):
    if plan["suite"] != "dev":
        seen = {region for row in memory["entries"] for region in row["parcels"]}
        if seen & {station["parcel"] for case in plan["cases"] for station in case["stations"]}:
            raise ValueError("长期记忆来源与评测地块重叠")


def audit_benchmark(plan, bank, data, run, run_path):
    identity = benchmark_identity(plan, data, bank)
    if (
        run.get("agent_trace_schema") != 1 or run["policy"] not in AGENT_POLICIES
        or run["threshold"] is not None or run["mask_intervals"] is not False
        or any(run[key] != identity[key] for key in ("plan", "versions", "inputs"))
    ):
        raise ValueError("Agent 记录与计划、模型库或在线输入不匹配")
    tape = read_json(run_path.parent / run["trace_path"])
    if tape.get("schema") != 1 or digest(tape) != run["trace_digest"] or tape["input"] != identity:
        raise ValueError("Agent 轨迹或身份不匹配")
    if tape.get("policy") not in ("llm-agent-live", "rule-agent") or (
        run["policy"] != "llm-agent-replay" and run["policy"] != tape["policy"]
    ):
        raise ValueError("Agent 轨迹的原策略不匹配")
    verify_memory_scope(plan, tape["memory"])
    if set(tape["cases"]) != {str(case["id"]) for case in plan["cases"]}:
        raise ValueError("Agent 轨迹题目不匹配")
    for case, expected in zip(plan["cases"], run["cases"], strict=True):
        result = episode_agent(bank, data, plan, case, "llm-agent-replay", tape, None)
        if result != expected:
            raise ValueError("Agent 运行记录与离线复算不同")


def promote(plan_dir, bank, run_paths, out):
    """只从已离线复核的开发运行归纳，不接触私有 D。"""
    from ..benchmark.radio import Data

    plan = read_json(Path(plan_dir) / "plan.json")
    if plan["suite"] != "dev":
        raise ValueError("只有开发计划可晋升长期记忆")
    data = Data(plan, bank)
    scope = scope_for(bank, [0.01, 0.1], "benchmark")
    aggregates = {}
    for path in map(Path, run_paths):
        run = read_json(path)
        audit_benchmark(plan, bank, data, run, path)
        for case in run["cases"]:
            for station in case["stations"]:
                events = station["events"]
                for checked in events:
                    if checked["purpose"] != "postcheck" or checked["decision"] not in ("confirm", "rollback"):
                        continue
                    key = (bank.profiles[checked["peer"]].identity,
                           bank.profiles[checked["active"]].identity,
                           station["cap"], station["pair"], checked["decision"])
                    aggregates.setdefault(key, set()).add(station["parcel"])
    entries = [
        dict(scope=scope, budget=[cap, pair], active_version=active, candidate_version=candidate,
             status=status, regions=len(parcels), parcels=sorted(parcels))
        for (active, candidate, cap, pair, status), parcels in sorted(aggregates.items())
        if len(parcels) >= 2
    ]
    write_json(out, dict(schema=1, entries=entries))
