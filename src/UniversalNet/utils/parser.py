"""读取统一的 TXT 清单入口及训练、评估参数。"""

import argparse
import json
from pathlib import Path

from models import ARCHITECTURES


DEFAULT_OUTPUT_ROOT = Path(__file__).resolve().parents[1] / "exps"
_TENSOR_DEFAULTS = {
    "encoder": "transnet", "decoder": "transnet",
    "channel": 2, "nt": 32, "nc": 32, "cr": 4, "d_model": 64,
    "dim_feedforward": 2048, "hidden": 16, "num_blocks": 2,
}
_SHAPE_FIELDS = ("channel", "nt", "nc")
_FEEDBACK_ONLY = (
    "mode", "quant_bits", "code_dim", "max_clusters", "cluster_energy",
    "angle_oversample", "delay_oversample", "phase_bits",
)


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="UniversalNet CSI feedback training")
    p.add_argument("manifest", nargs="?", help="TXT listing split,path per line")
    p.add_argument("--data_manifest", help="alternative spelling for the manifest path")
    p.add_argument("--exp_name", default="basic")
    p.add_argument("--output_root", default=str(DEFAULT_OUTPUT_ROOT))
    p.add_argument("--encoder", choices=ARCHITECTURES)
    p.add_argument("--decoder", choices=ARCHITECTURES)
    p.add_argument("--architecture", choices=ARCHITECTURES)
    p.add_argument("--mode", choices=["plain", "eg"])
    p.add_argument("--cluster_energy", type=float)
    for name in ("channel", "nt", "nc", "cr", "d_model", "dim_feedforward", "hidden", "num_blocks",
                 "quant_bits", "code_dim", "max_clusters",
                 "angle_oversample", "delay_oversample", "phase_bits"):
        p.add_argument("--" + name, type=int)
    for name, default in (
        ("epochs", 200), ("batch_size", 256), ("workers", 0), ("seed", 42), ("torch_num_threads", 4),
    ):
        p.add_argument("--" + name, type=int, default=default)
    p.add_argument("--lr_init", type=float, default=2e-4)
    p.add_argument("--lr_min", type=float, help="cosine learning rate floor (default: 5e-5)")
    p.add_argument("--weight_decay", type=float, default=1e-3)
    p.add_argument("--scheduler", choices=["const", "cosine"], default="cosine")
    p.add_argument("--warmup_epochs", type=int, help="cosine warmup epochs (default: 10%% of training)")
    p.add_argument("--cpu", action="store_true")
    p.add_argument("--gpu", type=int, default=0)
    p.add_argument("--evaluate", action="store_true")
    p.add_argument("--pretrained")
    p.add_argument("--eval_interval", type=int, default=1, help="validate every N epochs (and at the final epoch)")
    p.add_argument("--eval_test", action="store_true", help="also log held-out test metrics at each validation")
    p.add_argument("--resume", action="store_true", help="resume an --eval_test training run from last.pth")
    args = p.parse_args(argv)
    if bool(args.manifest) == bool(args.data_manifest):
        p.error("provide one TXT manifest path")
    args.data_manifest = args.manifest or args.data_manifest
    del args.manifest
    for name in ("channel", "nt", "nc", "cr", "d_model", "dim_feedforward",
                 "hidden", "epochs", "batch_size", "torch_num_threads"):
        value = getattr(args, name)
        if value is not None and value <= 0:
            p.error(name + " must be positive")
    if args.workers < 0:
        p.error("workers must be nonnegative")
    if args.warmup_epochs is not None and not 0 <= args.warmup_epochs < args.epochs:
        p.error("--warmup_epochs must be nonnegative and less than --epochs")
    if args.lr_min is None:
        args.lr_min = 5e-5
    elif not 0 <= args.lr_min <= args.lr_init:
        p.error("--lr_min must be between zero and --lr_init")
    if args.num_blocks is not None and args.num_blocks < 0:
        p.error("num_blocks must be nonnegative")
    if args.evaluate and not args.pretrained:
        p.error("--evaluate requires --pretrained")
    if args.eval_interval < 1:
        p.error("--eval_interval must be positive")
    if args.evaluate and args.eval_test:
        p.error("--eval_test is for training")
    if args.resume and (not args.eval_test or args.pretrained or args.workers != 0):
        p.error("--resume requires --eval_test, --workers 0 and no --pretrained")
    return args


def _checked_tensor_config(raw, where):
    """校验保存的 .pt 模型结构：必需字段齐全、名称与整数合法，坏配置直接报错。"""
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: saved model configuration must be a JSON object")
    unknown = sorted(set(raw) - set(_TENSOR_DEFAULTS))
    missing = sorted(set(_TENSOR_DEFAULTS) - {"hidden", "num_blocks"} - set(raw))
    if unknown or missing:
        problems = ([f"unknown fields {unknown}"] if unknown else []) + (
            [f"missing fields {missing}"] if missing else [])
        raise ValueError(f"{where}: saved model configuration has " + " and ".join(problems))
    config = dict(raw)
    for name in ("encoder", "decoder"):
        if not isinstance(config[name], str) or config[name].lower() not in ARCHITECTURES:
            raise ValueError(f"{where}: unsupported saved {name} {config[name]!r}")
        config[name] = config[name].lower()
    for name in set(config) - {"encoder", "decoder"}:
        value = config[name]
        if type(value) is not int or value < (0 if name == "num_blocks" else 1):
            raise ValueError(f"{where}: invalid saved {name} {value!r}")
    return config


def _saved_tensor_config(checkpoint, checkpoint_path):
    """返回 (保存的结构配置, 来源)：优先 checkpoint 的 model_config，
    旧权重回退到约定目录 <exp>/checkpoints/*.pth 同级的 <exp>/args.json。"""
    if checkpoint is None:
        return {}, None
    if "feedback_config" in checkpoint:
        raise ValueError("checkpoint holds a parcel feedback model; list parcel .npy files instead")
    if "model_config" in checkpoint:
        return _checked_tensor_config(checkpoint["model_config"], "checkpoint model_config"), "checkpoint"
    path = Path(checkpoint_path).resolve()
    args_path = path.parent.parent / "args.json"
    if path.parent.name != "checkpoints" or not args_path.is_file():
        return {}, None
    try:
        record = json.loads(args_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError(f"{args_path}: cannot read saved model configuration: {error}") from error
    if not isinstance(record, dict):
        raise ValueError(f"{args_path}: saved run arguments must be a JSON object")
    if "feedback_config" in record:
        raise ValueError(f"{args_path}: describes a parcel feedback model; list parcel .npy files instead")
    if "model_config" in record:
        raw = record["model_config"]
    else:
        # 旧 args.json 把结构参数与运行参数平铺在一起。
        raw = {name: record[name] for name in _TENSOR_DEFAULTS if name in record}
    return _checked_tensor_config(raw, str(args_path)), str(args_path)


def tensor_model_config(args, checkpoint, data_shape=None, checkpoint_path=None):
    """解析 .pt 模型结构，返回 (配置, 来源)。

    优先级：保存配置 > 显式参数 > 由数据推断的 channel/nt/nc > 默认值；
    显式参数须与保存配置一致，四维数据时最终 (channel, nt, nc) 须与数据一致。
    """
    if any(getattr(args, field) is not None for field in _FEEDBACK_ONLY):
        raise ValueError("feedback options require a manifest of parcel .npy files")
    saved, source = _saved_tensor_config(checkpoint, checkpoint_path)
    inferred = dict(zip(_SHAPE_FIELDS, data_shape)) if data_shape is not None else {}
    config = {}
    for name, default in _TENSOR_DEFAULTS.items():
        value = getattr(args, name)
        if args.architecture is not None and name in ("encoder", "decoder"):
            if value is not None and value != args.architecture:
                raise ValueError(f"--{name} differs from --architecture")
            value = args.architecture
        if value is not None and name in saved and value != saved[name]:
            raise ValueError(f"incompatible tensor checkpoint option: {name} "
                             f"(saved {saved[name]!r} in {source})")
        if name in saved:
            config[name] = saved[name]
        elif value is not None:
            config[name] = value
        else:
            config[name] = inferred.get(name, default)
    shape = tuple(config[name] for name in _SHAPE_FIELDS)
    if data_shape is not None and shape != tuple(data_shape):
        raise ValueError(f"model (channel, nt, nc)={shape} differs from data shape {tuple(data_shape)}")
    if "transnet" in (config["encoder"], config["decoder"]):
        width = config["d_model"]
        size = config["channel"] * config["nt"] * config["nc"]
        if width % 2 or size % width:
            raise ValueError(f"TransNet requires an even d_model that divides input size {size}, got {width}")
    return config, source or ("data and defaults" if inferred else "defaults")
