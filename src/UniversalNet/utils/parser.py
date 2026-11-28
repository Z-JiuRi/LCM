"""旧张量入口与版本化 CSI 反馈入口的参数。"""

import argparse


_LEGACY_MODEL_DEFAULTS = {
    "channel": 2, "nt": 32, "nc": 32, "cr": 4, "d_model": 64,
    "dim_feedforward": 2048, "hidden": 16, "num_blocks": 2,
}
_FEEDBACK_ONLY = (
    "architecture", "mode", "quant_bits", "code_dim", "max_clusters", "cluster_energy",
    "angle_oversample", "delay_oversample", "phase_bits",
)


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="UniversalNet CSI feedback training")
    for name in ("train_path", "val_path", "test_path", "data_manifest"):
        p.add_argument("--" + name)
    p.add_argument("--exp_name", default="basic")
    p.add_argument("--output_root", default="exps")
    p.add_argument("--encoder", choices=[
        "csinet", "cnn", "cbam_cnn", "crnet", "clnet", "transnet", "resnet", "dscnn",
        "convnext", "mlp_mixer", "attention_cnn", "swin", "mlp_ae", "sparse_resnet",
    ])
    p.add_argument("--decoder", choices=["transnet", "cnn_residual", "hybrid"])
    p.add_argument("--architecture", choices=["csinet_plus", "crnet", "transnet"])
    p.add_argument("--mode", choices=["plain", "eg"])
    p.add_argument("--cluster_energy", type=float)
    for name in (*_LEGACY_MODEL_DEFAULTS, "quant_bits", "code_dim", "max_clusters",
                 "angle_oversample", "delay_oversample", "phase_bits"):
        p.add_argument("--" + name, type=int)
    for name, default in (
        ("epochs", 200), ("batch_size", 256), ("workers", 0), ("seed", 42), ("torch_num_threads", 4),
    ):
        p.add_argument("--" + name, type=int, default=default)
    p.add_argument("--lr_init", type=float, default=2e-4)
    p.add_argument("--weight_decay", type=float, default=1e-3)
    p.add_argument("--scheduler", choices=["const", "cosine"], default="cosine")
    p.add_argument("--cpu", action="store_true")
    p.add_argument("--gpu", type=int, default=0)
    p.add_argument("--evaluate", action="store_true")
    p.add_argument("--pretrained")
    args = p.parse_args(argv)
    legacy_paths = (args.train_path, args.val_path, args.test_path)
    if args.data_manifest:
        if any(legacy_paths):
            p.error("--data_manifest is mutually exclusive with the three .pt paths")
        if any(value is not None for value in (args.encoder, args.decoder, args.hidden, args.num_blocks)):
            p.error("--data_manifest uses paired --architecture instead of legacy encoder/decoder options")
        if args.channel not in (None, 2):
            p.error("--data_manifest requires real/imaginary channels")
        if not args.evaluate and not args.pretrained:
            if args.architecture is None or (args.code_dim is None and args.cr is None):
                p.error("training from scratch requires --architecture and --code_dim (or --cr)")
    else:
        if not all(legacy_paths):
            p.error("provide --data_manifest or all three of --train_path/--val_path/--test_path")
        if any(getattr(args, field) is not None for field in _FEEDBACK_ONLY):
            p.error("paired feedback options require --data_manifest")
        args.encoder = args.encoder or "transnet"
        args.decoder = args.decoder or "transnet"
        for name, default in _LEGACY_MODEL_DEFAULTS.items():
            if getattr(args, name) is None:
                setattr(args, name, default)
    for name in (*_LEGACY_MODEL_DEFAULTS, "epochs", "batch_size", "torch_num_threads"):
        value = getattr(args, name)
        if value is not None and value <= 0:
            p.error(name + " must be positive")
    if args.workers < 0:
        p.error("workers must be nonnegative")
    if args.evaluate and not args.pretrained:
        p.error("--evaluate requires --pretrained")
    return args


def legacy_args_record(args):
    extra = {*_FEEDBACK_ONLY, "data_manifest"}
    return {name: value for name, value in vars(args).items() if name not in extra}
