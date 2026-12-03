"""从仓库根通过 python -m src.LCMAgent 调用。"""

import argparse
import hashlib
import json
import sys
from collections import Counter
from pathlib import Path

import torch

from .agent.integration import AGENT_POLICIES, ensure_paths, run_scenario, settings
from .bank.registry import Bank
from .env.replay import replay
from .policies.llm import DEFAULT_ENV, PROMPT, Config, fingerprint
from .policies.transcript import LLMPolicy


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
    replaying.add_argument(
        "--policy", choices=("rule", "rule-adaptive", "llm-live", "llm-replay", *AGENT_POLICIES), default="rule"
    )
    replaying.add_argument(
        "--env-file", type=Path, help="在线模式的配置，默认使用模块目录下的 .env"
    )
    replaying.add_argument(
        "--policy-trace", type=Path, help="在线新建或离线读取的公开决策记录 JSONL"
    )
    replaying.add_argument("--agent-state", type=Path)
    replaying.add_argument("--resume-agent", action="store_true")
    replaying.add_argument("--memory-snapshot", type=Path)
    replaying.add_argument("--monitor-pilots", type=int)
    replaying.add_argument("--agent-token-field", choices=("max_tokens", "max_completion_tokens"))
    return parser.parse_args(argv)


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
    scenario = json.loads(args.scenario.read_text(encoding='utf-8'))
    if not isinstance(scenario, dict) or {"policy", "adaptive"} & scenario.keys():
        raise ValueError("scenario must be a JSON object containing replay parameters")
    base = args.scenario.resolve().parent
    if args.policy in AGENT_POLICIES:
        trace = args.policy_trace or args.output.with_suffix(".agent-trace.json")
        ensure_paths(args.output, trace, args.agent_state, args.policy, args.resume_agent)
        opts = settings(
            4096 if args.monitor_pilots is None else args.monitor_pilots,
            args.agent_token_field or "max_tokens",
        )
        result = run_scenario(
            bank, base, scenario, args.policy, env=args.env_file, trace=trace,
            state=args.agent_state, resume=args.resume_agent, memory=args.memory_snapshot,
            options=opts,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as stream:
            json.dump(result, stream, ensure_ascii=False, allow_nan=False, indent=2)
            stream.write("\n")
        print(args.output)
        return 0
    if (args.agent_state or args.resume_agent or args.memory_snapshot
            or args.monitor_pilots is not None or args.agent_token_field):
        raise ValueError("Agent 选项仅适用于 Agent 策略")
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
    with args.output.open('x', encoding='utf-8') as f:
        f.write(output + '\n')
    print(
        json.dumps(
            dict(
                output=str(args.output),
                windows=len(result['events']),
                final_active=result['final_active'],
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
