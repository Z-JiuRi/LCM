"""从显式 CLI 和 checkpoint 解析一个可重载的反馈配置。"""

from dataclasses import asdict, fields

import torch

from models.feedback import FeedbackConfig


def resolve_feedback_config(args):
    checkpoint = None
    restored = None
    if args.pretrained:
        checkpoint = torch.load(args.pretrained, weights_only=True, map_location="cpu")
        if not isinstance(checkpoint, dict) or "state_dict" not in checkpoint:
            raise ValueError("invalid pretrained checkpoint")
        restored = FeedbackConfig.from_spec(checkpoint.get("feedback_config"))
    values = asdict(restored) if restored is not None else {
        "architecture": "transnet", "mode": "plain", "quant_bits": 0,
        "nt": 32, "nc": 64, "d_model": 64, "dim_feedforward": 2048,
        "cluster_energy": 0.99, "angle_oversample": 2, "delay_oversample": 2, "phase_bits": 2,
    }
    for field in fields(FeedbackConfig):
        name = field.name
        value = getattr(args, name)
        if value is not None:
            values[name] = value
    size = 2 * values["nt"] * values["nc"]
    if args.cr is not None:
        if size % args.cr:
            raise ValueError("input dimension must be divisible by cr")
        implied = size // args.cr
        if args.code_dim is not None and args.code_dim != implied:
            raise ValueError("code_dim and cr disagree")
        values["code_dim"] = implied
    elif "code_dim" not in values:
        if size % 4:
            raise ValueError("specify code_dim for an input dimension not divisible by the default cr=4")
        values["code_dim"] = size // 4
    values.setdefault("max_clusters", min(8, values["nt"], values["nc"]))
    config = FeedbackConfig(**values)
    if restored is not None:
        saved = asdict(restored)
        chosen = asdict(config)
        if not args.evaluate and saved["quant_bits"] == 0:
            # 允许同一骨干和处理链从浮点 checkpoint 热启动 QAT。
            saved["quant_bits"] = chosen["quant_bits"]
        differences = [name for name in saved if saved[name] != chosen[name]]
        if differences:
            raise ValueError("incompatible checkpoint options: " + ", ".join(differences))
    return config, checkpoint
