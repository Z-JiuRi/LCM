"""Benchmark 独立模块 CLI：prepare / run / score / compare / calibrate。"""

import argparse
import json
import sys
from pathlib import Path

from ..bank.registry import BankError
from .common import ALL_SUITES
from .compare import calibrate_thresholds, compare_runs
from .prepare import prepare_benchmark
from .runner import run_benchmark
from .scoring import score_benchmark


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='python -m src.LCMAgent.benchmark',
        description='CSI 压缩反馈区域模型管理 benchmark 工具链',
    )
    sub = parser.add_subparsers(dest='command', required=True)

    p_prep = sub.add_parser('prepare', help='只读几何与 sidecar 生成公开计划与私有 D 清单')
    p_prep.add_argument(
        '--data', required=True, type=Path, help='含 parcels/ 与 association.npz 的数据根'
    )
    p_prep.add_argument('--suite', required=True, choices=ALL_SUITES, help='实验套件类型')
    p_prep.add_argument('--out', required=True, type=Path, help='新计划输出目录')
    p_prep.add_argument(
        '--parcels', type=str, default=None, help='仅开发/压力模式允许的地块子集（逗号分隔）'
    )
    p_prep.add_argument('--seed', type=int, default=42, help='确定性采样与随机起点种子')
    p_prep.add_argument(
        '--quota', type=int, default=None, help='路线总配对窗口额度（仅 route9/route20）'
    )

    p_run = sub.add_parser('run', help='执行单策略在线会话（独立于私有 D）')
    p_run.add_argument('--plan', required=True, type=Path, help='冻结计划目录或 public_plan.json')
    p_run.add_argument('--bank', required=True, type=Path, help='训练模型库父目录')
    p_run.add_argument(
        '--policy',
        required=True,
        choices=(
            'hold',
            'one-eg',
            'rule',
            'rule-adaptive',
            'rule-hold',
            'llm',
            'llm-live',
            'llm-replay',
        ),
        help='在线策略标识',
    )
    p_run.add_argument('--threshold', type=float, default=None, help='rule-hold 先验改善阈值（dB）')
    p_run.add_argument('--label', type=str, default=None, help='区分同策略不同运行的标签')
    p_run.add_argument('--trace', type=Path, default=None, help='LLM 录制写入或离线重放 JSONL 路径')
    p_run.add_argument('--env-file', type=Path, default=None, help='llm-live 的配置文件路径')
    p_run.add_argument('--mask-intervals', action='store_true', help='开发集遮去已结算测量区间消融')
    p_run.add_argument(
        '--data', type=Path, default=None, help='可选数据目录重定位（须通过批次哈希核验）'
    )
    p_run.add_argument('--out', required=True, type=Path, help='在线运行输出 JSON 文件')

    p_score = sub.add_parser('score', help='统一对已完成运行做 64/8 频点离线揭盲评分')
    p_score.add_argument('--plan', required=True, type=Path, help='含公开与私有清单的计划目录')
    p_score.add_argument('--bank', required=True, type=Path, help='训练模型库父目录')
    p_score.add_argument(
        '--runs', required=True, nargs='+', type=Path, help='一个或多个已完成运行 JSON'
    )
    p_score.add_argument(
        '--data', type=Path, default=None, help='可选数据目录重定位（须通过批次哈希核验）'
    )
    p_score.add_argument('--out', required=True, type=Path, help='评分输出新目录')

    p_cmp = sub.add_parser('compare', help='对同计划两策略评分结果做配对比较与簇 bootstrap')
    p_cmp.add_argument('--scores', required=True, type=Path, help='score 输出目录或 bundle.json')
    p_cmp.add_argument('--left', required=True, type=str, help='主比较左策略标签')
    p_cmp.add_argument('--right', required=True, type=str, help='主比较右策略标签')
    p_cmp.add_argument('--out', required=True, type=Path, help='比较结果输出 JSON 文件')

    p_cal = sub.add_parser('calibrate', help='在开发套件上选定 rule-hold 阈值并统计 C 测量精度')
    p_cal.add_argument('--scores', required=True, type=Path, help='开发套件 score 输出目录')
    p_cal.add_argument('--out', required=True, type=Path, help='校准输出 JSON 文件')

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == 'prepare':
            summary = prepare_benchmark(
                args.data,
                args.suite,
                args.out,
                parcels_csv=args.parcels,
                seed=args.seed,
                quota=args.quota,
            )
        elif args.command == 'run':
            summary = run_benchmark(
                args.plan,
                args.bank,
                args.policy,
                args.out,
                threshold=args.threshold,
                label=args.label,
                trace_path=args.trace,
                env_file=args.env_file,
                mask_intervals=args.mask_intervals,
                data_override=args.data,
            )
        elif args.command == 'score':
            summary = score_benchmark(
                args.plan,
                args.bank,
                args.runs,
                args.out,
                data_override=args.data,
            )
        elif args.command == 'compare':
            summary = compare_runs(args.scores, args.left, args.right, args.out)
        elif args.command == 'calibrate':
            summary = calibrate_thresholds(args.scores, args.out)
        else:
            raise ValueError(f'unknown command: {args.command!r}')
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    except (ValueError, OSError, BankError) as exc:
        print(f'invalid_input: {exc}', file=sys.stderr)
        return 2
