"""独立 CLI；输入、公开决策与私有评分的边界与旧的 bank-replay 无关。"""

import argparse
import sys
from pathlib import Path

import torch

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
    online.add_argument("--policy", choices=POLICIES, required=True)
    online.add_argument("--threshold", type=float, help="rule-hold 的 NMSE 先验差，默认 0.5 dB")
    online.add_argument("--label")
    online.add_argument("--env-file", type=Path)
    online.add_argument("--trace", type=Path)
    online.add_argument("--mask-intervals", action="store_true")
    judge = commands.add_parser("score", help="对完整在线结果统一评分")
    judge.add_argument("--runs", nargs="+", type=Path, required=True)
    cmp = commands.add_parser("compare", help="同计划策略的配对比较")
    cmp.add_argument("--left", required=True)
    cmp.add_argument("--right", required=True)
    cal = commands.add_parser("calibrate", help="由开发结果选强规则阈值")
    for cmd in (online, judge):
        cmd.add_argument("--plan", type=Path, required=True)
        cmd.add_argument("--bank", type=Path, required=True)
    for cmd in (cal, cmp):
        cmd.add_argument("--scores", type=Path, required=True)
    for cmd in (prep, online, judge, cmp, cal):
        cmd.add_argument("--out", type=Path, required=True)
    a = parser.parse_args(argv)
    try:
        if a.out.exists():
            raise FileExistsError(a.out)
        torch.set_num_threads(2)
        if a.cmd == "prepare":
            keys = [int(k) for k in a.parcels.split(",")] if a.parcels is not None else None
            prepare(a.data, a.suite, a.out, seed=a.seed, parcels=keys, quota=a.quota)
        elif a.cmd == "run":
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
