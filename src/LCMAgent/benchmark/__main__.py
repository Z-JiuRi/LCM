"""独立 CLI；输入、公开决策与私有评分的边界与旧的 bank-replay 无关。"""

import argparse
import sys
from pathlib import Path

import torch

from ..agent.memory import promote_memory
from ..agent.trace import frequency_grid_digest
from ..bank.registry import Bank
from .analysis import calibrate, compare
from .artifacts import read_json
from .audit import audit_agent
from .plan import DEV, REPLAY_DEV, SUITES, parcel, prepare
from .policy import POLICIES
from .radio import Data
from .runner import run
from .scoring import score


def add_agent_run_args(parser):
    parser.add_argument("--agent-state", type=Path, help="Agent 每题 SQLite 状态目录")
    parser.add_argument(
        "--resume-agent", action="store_true", help="从已有 --agent-state 目录断点续跑"
    )
    parser.add_argument("--memory-snapshot", type=Path, help="只读跨任务记忆快照 JSON")
    parser.add_argument("--skills-dir", type=Path, help="自定义 Skill 目录")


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
    online.add_argument(
        "--threshold", type=float, help="rule-hold/rule-agent 的 NMSE 先验差，默认 0.5 dB"
    )
    online.add_argument("--label")
    online.add_argument("--env-file", type=Path)
    online.add_argument("--trace", type=Path)
    online.add_argument("--mask-intervals", action="store_true")
    add_agent_run_args(online)
    judge = commands.add_parser("score", help="对完整在线结果统一评分")
    judge.add_argument("--runs", nargs="+", type=Path, required=True)
    cmp = commands.add_parser("compare", help="同计划策略的配对比较")
    cmp.add_argument("--left", required=True)
    cmp.add_argument("--right", required=True)
    cal = commands.add_parser("calibrate", help="由开发结果选强规则阈值")
    prom = commands.add_parser("promote-memory", help="由通过离线审计的开发集运行晋升记忆快照")
    prom.add_argument("--runs", nargs="+", type=Path, required=True)
    prom.add_argument("--namespace", default="default")
    prom.add_argument("--min-regions", type=int, default=2)
    prom.add_argument("--min-blocks", type=int, default=8)
    for cmd in (online, judge, prom):
        cmd.add_argument("--plan", type=Path, required=True)
        cmd.add_argument("--bank", type=Path, required=True)
    for cmd in (cal, cmp):
        cmd.add_argument("--scores", type=Path, required=True)
    for cmd in (prep, online, judge, cmp, cal, prom):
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
                agent_state=a.agent_state,
                resume_agent=a.resume_agent,
                memory_snapshot=a.memory_snapshot,
                skills_dir=a.skills_dir,
            )
        elif a.cmd == "score":
            score(a.plan, Bank.discover(a.bank), a.runs, a.out)
        elif a.cmd == "compare":
            compare(a.scores, a.left, a.right, a.out)
        elif a.cmd == "promote-memory":
            bank = Bank.discover(a.bank)
            plan = read_json(a.plan / "plan.json")
            dev_parcels = {parcel(key) for key in DEV + REPLAY_DEV}
            if plan["suite"] != "dev" or not set(plan["parcels"]) <= dev_parcels:
                raise ValueError("only development benchmark runs are admitted for memory promotion")
            data = Data(plan, bank)
            rows = []
            for path in a.runs:
                rows.extend(audit_agent(plan, bank, data, read_json(path), path, include_evidence=True))
            promote_memory(
                rows,
                namespace=a.namespace,
                frequency_grid_sha256=frequency_grid_digest(bank.frequency_grid_hz),
                out_path=a.out,
                min_regions=a.min_regions,
                min_blocks=a.min_blocks,
            )
        else:
            calibrate(a.scores, a.out)
        print(a.out)
        return 0
    except (OSError, ValueError, KeyError, RuntimeError, TypeError, ArithmeticError) as error:
        print(f"benchmark: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
