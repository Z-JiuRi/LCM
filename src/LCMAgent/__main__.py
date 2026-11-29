"""从仓库根通过 python -m src.LCMAgent 调用。"""

import argparse
import json
import sys
from pathlib import Path

import torch

from .bank.registry import Bank
from .env.replay import replay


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
        "--policy", choices=("rule", "llm-live", "llm-replay"), default="rule",
        help="候选策略；llm-live 在线调用并录制，llm-replay 只读录制、不联网",
    )
    replaying.add_argument(
        "--llm-record", type=Path, help="LLM 录制 JSONL（live 写新文件，replay 读取）"
    )
    replaying.add_argument("--llm-env", type=Path, help="端点配置，默认 src/LCMAgent/.env")
    replaying.add_argument("--llm-timeout", type=float, default=30.0, help="单次请求超时秒数")
    replaying.add_argument(
        "--selection", choices=("queue", "requery"),
        help="候选循环；rule 默认 queue（原行为），LLM 默认 requery",
    )
    args = parser.parse_args(argv)
    if args.command == "bank-replay" and args.policy != "rule" and args.llm_record is None:
        parser.error("LLM policies require --llm-record")
    return args


def make_policy(args):
    if args.policy == "rule":
        return None
    from .policies import llm

    if args.policy == "llm-replay":
        return llm.ReplayPolicy(args.llm_record)
    settings = llm.load_env(args.llm_env or llm.DEFAULT_ENV)
    return llm.LivePolicy(settings, timeout=args.llm_timeout, record=args.llm_record)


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
    if not isinstance(scenario, dict) or "policy" in scenario:
        raise ValueError("scenario must be a JSON object containing replay parameters")
    rules = dict(scenario.get("rules") or {})
    selection = args.selection or ("queue" if args.policy == "rule" else "requery")
    if args.selection is None and "selection" in rules:
        selection = rules["selection"]
    elif rules.get("selection", selection) != selection:
        raise ValueError("--selection disagrees with the scenario rules")
    scenario["rules"] = dict(rules, selection=selection)
    policy = make_policy(args)
    try:
        result = replay(bank, args.scenario.resolve().parent, policy=policy, **scenario)
    finally:
        if policy is not None:
            policy.close()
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
