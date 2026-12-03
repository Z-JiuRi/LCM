"""独立 CLI；输入、公开决策与私有评分的边界与旧的 bank-replay 无关。"""

import argparse
import sys
from pathlib import Path

import torch

from ..agent.integration import AGENT_POLICIES, promote, run_benchmark, settings
from ..bank.registry import Bank
from .analysis import calibrate, compare
from .plan import SUITES, prepare
from .policy import POLICIES
from .runner import run
from .scoring import score


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m src.LCMAgent.benchmark")
    commands = parser.add_subparsers(dest="cmd", required=True)
    prep = commands.add_parser("prepare", help="冻结空间划分与实验题目")
    prep.add_argument("--data", type=Path, required=True)
    prep.add_argument("--suite", choices=SUITES, required=True)
    prep.add_argument("--seed", type=int, default=42)
    prep.add_argument("--quota", type=int)
    prep.add_argument("--parcels", help="开发子集，例 0015,0050")
    online = commands.add_parser("run", help="执行一套策略，不读私有 D")
    online.add_argument("--policy", choices=(*POLICIES, *AGENT_POLICIES), required=True)
    online.add_argument("--threshold", type=float, help="rule-hold 的 NMSE 先验差，默认 0.5 dB")
    online.add_argument("--label")
    online.add_argument("--env-file", type=Path)
    online.add_argument("--trace", type=Path)
    online.add_argument("--mask-intervals", action="store_true")
    online.add_argument("--agent-state", type=Path)
    online.add_argument("--resume-agent", action="store_true")
    online.add_argument("--memory-snapshot", type=Path)
    online.add_argument("--monitor-pilots", type=int)
    online.add_argument("--agent-token-field", choices=("max_tokens", "max_completion_tokens"))
    promotion = commands.add_parser("promote-memory", help="从审计通过的开发集 Agent 运行晋升经验")
    promotion.add_argument("--runs", nargs="+", type=Path, required=True)
    judge = commands.add_parser("score", help="对完整在线结果统一评分")
    judge.add_argument("--runs", nargs="+", type=Path, required=True)
    cmp = commands.add_parser("compare", help="同计划策略的配对比较")
    cmp.add_argument("--left", required=True)
    cmp.add_argument("--right", required=True)
    cal = commands.add_parser("calibrate", help="由开发结果选强规则阈值")
    for cmd in (online, judge, promotion):
        cmd.add_argument("--plan", type=Path, required=True)
        cmd.add_argument("--bank", type=Path, required=True)
    for cmd in (cal, cmp):
        cmd.add_argument("--scores", type=Path, required=True)
    for cmd in (prep, online, judge, cmp, cal, promotion):
        cmd.add_argument("--out", type=Path, required=True)
    a = parser.parse_args(argv)
    try:
        if a.out.exists():
            raise FileExistsError(a.out)
        torch.set_num_threads(2)
        if a.cmd == "prepare":
            keys = [int(k) for k in a.parcels.split(",")] if a.parcels is not None else None
            prepare(a.data, a.suite, a.out, seed=a.seed, parcels=keys, quota=a.quota)
        elif a.cmd == "run" and a.policy in AGENT_POLICIES:
            run_benchmark(
                a.plan, Bank.discover(a.bank), a.policy, a.out,
                label=a.label, trace=a.trace, env=a.env_file, mask=a.mask_intervals,
                threshold=a.threshold, state=a.agent_state, resume=a.resume_agent,
                memory=a.memory_snapshot, options=settings(
                    4096 if a.monitor_pilots is None else a.monitor_pilots,
                    a.agent_token_field or "max_tokens",
                ),
            )
        elif a.cmd == "run":
            if (a.agent_state or a.resume_agent or a.memory_snapshot
                    or a.monitor_pilots is not None or a.agent_token_field):
                raise ValueError("Agent 选项仅适用于 Agent 策略")
            run(
                a.plan,
                Bank.discover(a.bank),
                a.policy,
                a.out,
                threshold=a.threshold,
                label=a.label,
                env=a.env_file,
                trace=a.trace,
                mask=a.mask_intervals,
            )
        elif a.cmd == "promote-memory":
            promote(a.plan, Bank.discover(a.bank), a.runs, a.out)
        elif a.cmd == "score":
            score(a.plan, Bank.discover(a.bank), a.runs, a.out)
        elif a.cmd == "compare":
            compare(a.scores, a.left, a.right, a.out)
        else:
            calibrate(a.scores, a.out)
        print(a.out)
        return 0
    except (OSError, ValueError, KeyError, RuntimeError, TypeError, ArithmeticError) as error:
        print(f"benchmark: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
