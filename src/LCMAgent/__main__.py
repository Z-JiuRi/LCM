"""从仓库根通过 python -m src.LCMAgent 调用。"""

import argparse
import hashlib
import json
import sys
from collections import Counter
from dataclasses import asdict
from pathlib import Path

import torch

from .agent.contracts import BudgetConfig
from .agent.csi_tools import build_csi_tool_registry
from .agent.memory import MemorySnapshot, memory_date
from .agent.model import AgentEndpointConfig, NativeClient
from .agent.replay_driver import run_window
from .agent.runtime import AgentRuntime
from .agent.skills import SkillManifest
from .agent.storage import RuntimeStore, canonical_sha256
from .agent.trace import (
    LiveClock,
    TraceClock,
    TraceModel,
    TraceReader,
    TraceToolReads,
    export_step_records,
    frequency_grid_digest,
    measurement_protocol_digest,
)
from .bank.registry import Bank
from .benchmark.artifacts import file_digest
from .engine.session import Rules, Session
from .env.replay import ReplayRadio, replay, scenario_windows
from .policies.llm import DEFAULT_ENV, PROMPT, Config, fingerprint
from .policies.rule_agent import RuleSensingModelAdapter
from .policies.transcript import LLMPolicy

LEGACY_CLI_POLICIES = ("rule", "rule-adaptive", "llm-live", "llm-replay")
AGENT_CLI_POLICIES = ("rule-agent", "llm-agent-live", "llm-agent-replay")
CLI_POLICIES = LEGACY_CLI_POLICIES + AGENT_CLI_POLICIES


def parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="python -m src.LCMAgent", description="CSI 编解码模型库的确定性生命周期管理"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("bank-list", help="检查并列出模型库条目")
    replaying = commands.add_parser("bank-replay", help="使用模型库回放地块窗口")
    for command in (listing, replaying):
        command.add_argument("--bank", required=True, type=Path, help="训练运行的共同父目录")
    replaying.add_argument("--scenario", required=True, type=Path, help="含地块窗口和预算的 JSON")
    replaying.add_argument("--output", required=True, type=Path, help="回放记录 JSON 新文件")
    replaying.add_argument("--policy", choices=CLI_POLICIES, default="rule")
    replaying.add_argument(
        "--env-file", type=Path, help="在线模式的配置，默认使用模块目录下的 .env"
    )
    replaying.add_argument("--policy-trace", type=Path, help="在线新建或离线读取的公开决策记录文件")
    replaying.add_argument("--agent-state", type=Path, help="Agent 模式 SQLite 状态文件路径")
    replaying.add_argument(
        "--resume-agent", action="store_true", help="从已有 --agent-state 断点续跑"
    )
    replaying.add_argument("--memory-snapshot", type=Path, help="只读跨任务记忆快照 JSON")
    replaying.add_argument("--skills-dir", type=Path, help="自定义 Skill 根目录")

    return parser.parse_args(argv)


def _run_agent_replay(args, bank, scenario, base):
    if args.env_file and args.policy != "llm-agent-live":
        raise ValueError("--env-file applies only to llm-live or llm-agent-live")
    if args.policy == "rule-agent" and args.policy_trace is not None:
        raise ValueError("--policy-trace applies only to LLM policies")
    if args.policy == "llm-agent-replay" and args.policy_trace is None:
        raise ValueError("llm-agent-replay requires --policy-trace")
    if args.resume_agent and args.agent_state is None:
        raise ValueError("--resume-agent requires --agent-state")

    state_path = args.agent_state or args.output.with_suffix(".sqlite")
    if state_path.resolve() == args.output.resolve():
        raise ValueError("agent state and output require distinct files")
    if args.resume_agent and not state_path.exists():
        raise FileNotFoundError(f"agent state does not exist for resume: {state_path}")
    if not args.resume_agent and state_path.exists():
        raise FileExistsError(f"agent state already exists: {state_path}")

    rules = Rules(**(scenario.get("rules") or {}))
    supported = bank.profiles.keys() if scenario.get("supported") is None else scenario["supported"]
    fallback = scenario["fallback"]
    seed = scenario.get("seed", 42)
    input_noise = scenario.get("input_noise", 0.01)
    pilot_noise = scenario.get("pilot_noise", 0.1)
    monitor_budget = scenario.get("monitor_pilot_budget", BudgetConfig().monitor_pilot_budget)

    cfg = None
    memory = None
    if args.policy != "llm-agent-replay":
        skills = SkillManifest.from_frozen(SkillManifest.discover(args.skills_dir).freeze())
        memory = MemorySnapshot.load(args.memory_snapshot) if args.memory_snapshot else None
    grid_sha = frequency_grid_digest(bank.frequency_grid_hz)
    proto_sha = measurement_protocol_digest(rules, input_noise=input_noise, pilot_noise=pilot_noise)

    trace_path = args.policy_trace
    if args.policy == "llm-agent-live" and trace_path is None:
        trace_path = args.output.with_name(args.output.name + ".agent_trace.json")
    if trace_path is not None and trace_path.resolve() == args.output.resolve():
        raise ValueError("policy trace and output require distinct files")
    if trace_path is not None and trace_path.resolve() == state_path.resolve():
        raise ValueError("policy trace and state require distinct files")
    if args.policy == "llm-agent-live" and trace_path.exists() and not args.resume_agent:
        raise FileExistsError(f"policy trace already exists: {trace_path}")

    reader = None
    replay_reads = None
    served_model_name = "rule-agent"
    token_field = "max_tokens"
    model_kind = "rule"
    client = None
    clock = LiveClock()

    if args.policy == "rule-agent":
        model = RuleSensingModelAdapter()
    elif args.policy == "llm-agent-live":
        cfg = AgentEndpointConfig.read(args.env_file or DEFAULT_ENV)
        client = NativeClient(cfg, case_id="cli")
        model = client
        served_model_name = cfg.model
        token_field = cfg.token_field
        model_kind = "provider"
    else:
        trace_doc = json.loads(trace_path.read_text(encoding="utf-8"))
        if trace_doc.get("schema") != 1:
            raise ValueError("unsupported agent trace schema")
        token_field = trace_doc.get("token_field", "max_tokens")
        served_model_name = trace_doc.get("model", "llm-agent-replay")
        reader = TraceReader(trace_doc["model_steps"], token_field=token_field)
        model = TraceModel(reader)
        replay_reads = TraceToolReads(reader)
        clock = TraceClock(reader.admission_times)
        model_kind = "provider"
        if args.memory_snapshot is not None or args.skills_dir is not None:
            raise ValueError("replay uses frozen skills and memory from its trace")
        skills = SkillManifest.from_frozen(trace_doc["skills"])
        memory = MemorySnapshot.from_dict(trace_doc["memory"]) if trace_doc["memory"] else None

    inputs = []
    for segment in scenario["segments"]:
        path = (base / segment["csi"]).resolve()
        inputs.append([file_digest(source) for source in (
            path, path.with_name("ue.npz"), path.parents[2] / "association.npz",
        )])

    profile_versions = {k: bank.profiles[k].identity for k in sorted(supported)}
    run_meta = {
        "schema_version": 1,
        "suite": "cli",
        "policy": args.policy,
        "scenario_digest": canonical_sha256(scenario),
        "inputs": inputs,
        "endpoint": cfg.identity() if cfg else None,
        "profile_versions": profile_versions,
        "frequency_grid_sha256": grid_sha,
        "measurement_protocol_sha256": proto_sha,
        "skills_digest": skills.manifest_digest(),
        "memory_snapshot_id": memory.snapshot_id if memory else None,
        "memory_snapshot_sha256": memory.snapshot_sha256 if memory else None,
        "token_field": token_field,
    }
    if args.policy == "llm-agent-replay":
        expected = dict(trace_doc["meta"], policy=args.policy, endpoint=None)
        run_meta["memory_as_of"] = expected["memory_as_of"]
        if expected != run_meta:
            raise ValueError("Agent trace does not match scenario inputs or frozen resources")
    session_id = "cli-session"
    thread_id = "cli-thread"
    budget = BudgetConfig()
    tools = build_csi_tool_registry()
    radio = ReplayRadio(bank, seed, input_noise, pilot_noise)

    events = []
    try:
        with RuntimeStore(
            state_path,
            profiles=bank.profiles,
            fallback=fallback,
            supported=supported,
            rules=rules,
        ) as store:
            if args.policy != "llm-agent-replay":
                saved_meta = store.read_meta() if args.resume_agent else None
                run_meta["memory_as_of"] = saved_meta["memory_as_of"] if saved_meta else memory_date()
            store.init_meta(run_meta, resume=args.resume_agent)
            init_session = Session(
                bank.profiles,
                fallback,
                supported,
                rules,
                adaptive=True,
                session_id=session_id,
                monitor_pilot_budget=monitor_budget,
            )
            store.init_session(init_session)
            runtime = AgentRuntime(
                store=store,
                model=model,
                tools=tools,
                clock=clock,
                budget=budget,
                skills=skills,
                memory_snapshot=memory,
                token_field=token_field,
                frequency_grid_sha256=grid_sha,
                measurement_protocol_sha256=proto_sha,
                replay_reads=replay_reads,
                model_kind=model_kind,
            )
            for scheduled, private_input in scenario_windows(
                scenario, base, bank, session_id=session_id, thread_id=thread_id
            ):
                settled = run_window(runtime, store, radio, scheduled, private_input)
                pub = settled.public_record
                plan = store.current_view(scheduled.key).plan
                ev = dict(
                    **asdict(plan.window),
                    ue_indices=private_input.ue_indices(),
                    cap_bits=scheduled.cap_bits,
                    pair_cap_bits=scheduled.pair_cap_bits,
                    service_bits=pub["service_bits"],
                    shadow_bits=pub["shadow_bits"],
                    pilot_symbols=pub["pilot_symbols"],
                    monitor_pilot_symbols=pub["monitor_pilot_symbols"],
                    monitor_requested=bool(pub["monitor_requested"]),
                    max_service_bits=pub["max_service_bits"],
                    max_pair_bits=pub["max_pair_bits"],
                    stale_reports_dropped=pub["stale_reports_dropped"],
                    decision=settled.decision,
                    final_status=settled.final_status,
                    next_active=settled.confirmed_active,
                    ticket=settled.ticket,
                    evidence_id=settled.evidence_id,
                )
                if pub.get("spatial_blocks") is not None:
                    ev["spatial_blocks"] = pub["spatial_blocks"]
                if pub.get("monitor_quality") is not None:
                    ev["service_quality"] = pub["monitor_quality"]
                if pub.get("gain_low") is not None or pub.get("gain_high") is not None:
                    ev["paired_users"] = pub["users"]
                    ev["gain_low"] = pub["gain_low"]
                    ev["gain_high"] = pub["gain_high"]
                events.append(ev)

            if reader is not None:
                reader.verify_fully_consumed()
            final_session = store.load_session_snapshot(session_id)
            model_steps = export_step_records(store.all_model_steps(thread_id))
            if reader is not None and model_steps != trace_doc["model_steps"]:
                raise ValueError("offline Agent steps differ from their trace")
    finally:
        if client is not None:
            client.close()

    if args.policy == "llm-agent-live" and trace_path is not None:
        trace_payload = {
            "schema": 1,
            "meta": run_meta,
            "model": served_model_name,
            "token_field": token_field,
            "skills_index": skills.index_summaries(),
            "skills": skills.freeze(),
            "memory": memory.to_dict() if memory else None,
            "memory_snapshot_id": memory.snapshot_id if memory else None,
            "model_steps": model_steps,
        }
        if trace_path.exists():
            if json.loads(trace_path.read_text(encoding="utf-8")) != trace_payload:
                raise ValueError("existing Agent trace differs after resume")
        else:
            trace_path.parent.mkdir(parents=True, exist_ok=True)
            with trace_path.open("x", encoding="utf-8") as tf:
                tf.write(
                    json.dumps(trace_payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
                )

    step_status_counts = dict(Counter(s["status"] for s in model_steps))
    result = dict(
        agent_trace_schema=1,
        events=events,
        model_steps=model_steps,
        final_active=final_session.active,
        pending=asdict(final_session.pending) if final_session.pending else None,
        profile_versions=profile_versions,
        policy_status_counts=step_status_counts,
        settings=dict(
            policy=args.policy,
            model=served_model_name,
            token_field=token_field,
            seed=seed,
            window_size=scenario.get("window_size", 16),
            fallback=fallback,
            rules=asdict(rules),
            input_noise=input_noise,
            pilot_noise=pilot_noise,
            agent_state=str(state_path),
            skills_digest=skills.manifest_digest(),
            memory_snapshot_id=memory.snapshot_id if memory else None,
        ),
    )
    return result, {"policy_status_counts": step_status_counts, "model_steps": len(model_steps)}


def run(args):
    listing = args.command == "bank-list"
    if not listing and args.output.exists():
        raise FileExistsError(f"output already exists: {args.output}")
    torch.set_num_threads(2)
    bank = Bank.discover(args.bank)
    if listing:
        print(
            json.dumps(
                dict(
                    profiles=[
                        dict(
                            name=p.name,
                            version=p.identity,
                            max_bits=p.max_bits,
                            val_nmse_db=p.val_nmse_db,
                        )
                        for p in bank.profiles.values()
                    ],
                    skipped=bank.skipped,
                ),
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    scenario = json.loads(args.scenario.read_text(encoding="utf-8"))
    if not isinstance(scenario, dict) or {"policy", "adaptive"} & scenario.keys():
        raise ValueError("scenario must be a JSON object containing replay parameters")
    base = args.scenario.resolve().parent

    if args.policy in AGENT_CLI_POLICIES:
        result, summary = _run_agent_replay(args, bank, scenario, base)
    else:
        if any(
            v
            for v in (
                args.agent_state,
                args.resume_agent,
                args.memory_snapshot,
                args.skills_dir,
            )
        ):
            raise ValueError("Agent options apply only to Agent policies")
        if args.env_file and args.policy != "llm-live":
            raise ValueError("--env-file applies only to llm-live")
        summary = {}
        if args.policy.startswith("llm-"):
            live = args.policy == "llm-live"
            trace = args.policy_trace
            if not live and trace is None:
                raise ValueError("llm-replay requires --policy-trace")
            if trace is None:
                trace = args.output.with_name(args.output.name + ".llm.jsonl")
            if trace.resolve() == args.output.resolve():
                raise ValueError("policy trace and output require distinct files")
            config = Config.read(args.env_file or DEFAULT_ENV) if live else None
            if live:
                trace.parent.mkdir(parents=True, exist_ok=True)
            with trace.open("x" if live else "r", encoding="utf-8") as stream:
                policy = LLMPolicy(stream, bank, scenario, config=config)
                result = replay(bank, base, policy=policy, adaptive=True, **scenario)
                result["settings"].update(policy=args.policy, model=policy.model)
                result["policy_calls"] = policy.calls
                summary["policy_status_counts"] = dict(Counter(c["status"] for c in policy.calls))
                summary["extra_reply_fields_count"] = sum(
                    c.get("extra_reply_fields", False) for c in policy.calls
                )
                result.update(summary)
            with trace.open("rb") as recorded:
                result["settings"].update(
                    trace_sha256=hashlib.file_digest(recorded, "sha256").hexdigest(),
                    prompt_sha256=fingerprint(PROMPT),
                )
        else:
            if args.policy_trace is not None:
                raise ValueError("--policy-trace applies only to LLM policies")
            result = replay(bank, base, adaptive=args.policy == "rule-adaptive", **scenario)
            if args.policy == "rule-adaptive":
                result["settings"]["policy"] = args.policy

    output = json.dumps(result, indent=2, ensure_ascii=False, allow_nan=False)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as f:
        f.write(output + "\n")
    print(
        json.dumps(
            dict(
                output=str(args.output),
                windows=len(result["events"]),
                final_active=result["final_active"],
                **summary,
            ),
            ensure_ascii=False,
        )
    )
    return 0


def main(argv=None):
    args = parse_args(argv)
    try:
        return run(args)
    except (ValueError, OSError) as exc:
        print(f"invalid_input: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
