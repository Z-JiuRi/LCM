"""命令行入口。

    python -m src.manager <命令> --config <配置.json> --exp-name <实验名> [--set 字段=值 ...]

每条命令的全部结果只写到 <workspace>/exps/<实验名>/，目录已存在则拒绝（不会覆盖旧结果）。

命令：
  prepare         新建基础模型实验：准备原 UniversalNet 可读的张量与 train_base.sh（不自动训练）
  register-base   登记同一实验里训练好的基础模型（exps/<实验名>/base/），写 model-manifest.json
  accept-base     人工确认基础训练合格（需 --note），之后 development/final 才能使用
  calibrate       新建校准实验：在开发地块做经验阈值校准，写 thresholds.json
  run             新建运行实验：跑一轮确定性规则管理（服务窗口 + 工具循环 + 私有评分）
  summarize       新建汇总实验：把 --runs 列出的多轮运行按配对键汇总（不能混 smoke 与正式结果）
  migrate-config  把旧版平铺配置转换成分组配置（只需要 --config 和 --output）

register-base 和 accept-base 作用在已有的基础模型实验上，不新建目录。
退出码：0 成功；2 配置或输入错误；1 执行错误。
"""

import argparse
import json
import sys
from pathlib import Path

from .core.config import (
    experiment_dir,
    load_config,
    migrate_legacy,
    parse_override,
    relink_experiments,
    validate_config,
    with_changes,
)
from .core.types import ManagerError

COMMANDS = [
    'prepare',
    'register-base',
    'accept-base',
    'calibrate',
    'run',
    'summarize',
    'migrate-config',
]


def parse_args(argv=None):
    """解析命令行参数；只提供固定子命令，冻结阈值只能来自校准实验，不能从命令行改。"""
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument('command', choices=COMMANDS)
    p.add_argument('--config', required=True, help='分组配置文件（migrate-config 时为旧版文件）')
    p.add_argument('--exp-name', help='实验名：结果写到 <workspace>/exps/<实验名>/')
    p.add_argument(
        '--set',
        action='append',
        default=[],
        metavar='字段=值',
        help='覆盖配置字段（值按 JSON 解析），可重复，如 --set policy=keep_base --set seed=29；\n'
        '路径只能改 base_exp / calibration_exp',
    )
    p.add_argument('--note', help='accept-base：验收说明（看了哪些指标/曲线）')
    p.add_argument('--runs', nargs='+', help='summarize：要汇总的运行（实验名或目录路径）')
    p.add_argument('--output', help='migrate-config：新配置文件路径')
    return p.parse_args(argv)


def migrate_config(source, output):
    """读取旧版平铺配置，写出分组配置；不覆盖已有文件。"""
    if not output:
        raise ManagerError('invalid_input', '--output required')
    data = json.loads(Path(source).read_text(encoding='utf-8'))
    migrated, dropped = migrate_legacy(data)
    with Path(output).open('x', encoding='utf-8') as f:
        f.write(json.dumps(migrated, ensure_ascii=False, indent=2) + '\n')
    return {'output': str(Path(output).resolve()), 'dropped_fields': dropped}


def build_config(args):
    """读取配置，套上 --exp-name 与 --set 覆盖，再整体校验一次。"""
    cfg = load_config(args.config)
    changes = dict(parse_override(item) for item in args.set)
    if args.exp_name:
        changes['exp_name'] = args.exp_name
    cfg = with_changes(cfg, **changes)
    if {'base_exp', 'calibration_exp'} & set(changes):
        relink_experiments(cfg, changes)
    experiment_dir(cfg)  # 实验名必填且必须是普通目录名
    validate_config(cfg)
    return cfg


def dispatch(args):
    """按命令调用对应模块；各模块按需导入，避免无关命令加载 torch。"""
    if args.command == 'migrate-config':
        return migrate_config(args.config, args.output)
    cfg = build_config(args)
    if args.command == 'prepare':
        from .offline.prepare import main_prepare

        return main_prepare(cfg)
    if args.command == 'register-base':
        from .offline.prepare import main_register

        return main_register(cfg)
    if args.command == 'accept-base':
        from .offline.prepare import accept_base

        return accept_base(experiment_dir(cfg), args.note)
    if args.command == 'run':
        from .engine.runner import run_episode

        return run_episode(cfg)
    if args.command == 'calibrate':
        from .offline.calibration import run_calibration

        return run_calibration(cfg)
    from .evaluation.summarize import main_summarize

    if not args.runs:
        raise ManagerError('invalid_input', '--runs required')
    return {'output': str(main_summarize(cfg, args.runs))}


def main(argv=None):
    """命令行主函数：打印 JSON 结果并返回退出码（0 成功 / 2 输入错误 / 1 执行错误）。"""
    args = parse_args(argv)
    try:
        result = dispatch(args)
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False, default=str))
        return 0
    except (ManagerError, ValueError, FileNotFoundError, FileExistsError) as exc:
        print(f'{getattr(exc, "code", "invalid_input")}: {exc}', file=sys.stderr)
        return 2
    except Exception as exc:
        print(f'execution_error: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
