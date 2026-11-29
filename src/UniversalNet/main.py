"""按 TXT 清单运行 CSI 训练与评估。"""

import json
from pathlib import Path

import numpy as np
import torch
from torch import nn

from dataloader.manifest import (load_manifest, load_tensors, read_manifest, read_tensors,
                                 tensor_shape)
from models.feedback import FeedbackModel
from utils import (FakeLR, Tester, Trainer, WarmUpCosineAnnealingLR, init_device,
                   init_model, load_weights, logger, read_checkpoint, setup_logging)
from utils.feedback_config import resolve_feedback_config
from utils.parser import parse_args, tensor_model_config


def main(argv=None):
    args = parse_args(argv)
    manifest = read_manifest(args.data_manifest)
    data_paths = manifest.paths()
    device, pin = init_device(args)
    checkpoint = read_checkpoint(args.pretrained) if args.pretrained else None
    splits = ("test",) if args.evaluate else ("train", "val")
    parcel_feedback = manifest.suffix == ".npy"
    metadata = {"data_manifest": str(manifest.path), "data_paths": data_paths}
    logged = dict(vars(args))
    if parcel_feedback:
        config = resolve_feedback_config(args, checkpoint)
        loaders, content, data_counts, frequency_grid = load_manifest(
            manifest, splits, config.nt, config.nc, args.batch_size, args.workers, pin,
        )
        if checkpoint is not None and checkpoint.get("frequency_grid_hz") is not None:
            if frequency_grid is None or not np.allclose(
                checkpoint["frequency_grid_hz"], frequency_grid, rtol=1e-8, atol=1e-8,
            ):
                raise ValueError("frequency grid is missing or differs from the checkpoint")
        model = FeedbackModel(config).to(device)
        if checkpoint is not None:
            model.load_state_dict(checkpoint["state_dict"], strict=True)
        metadata.update({
            "feedback_config": config.as_spec(),
            "manifest_text": content,
            "data_counts": data_counts,
            "frequency_grid_hz": frequency_grid,
        })
        for key in ("encoder", "decoder", "cr"):
            logged.pop(key)
    else:
        if not args.evaluate and "test" in data_paths:
            # 兼容既有 .pt 流程：训练结束后在 test 上评分（manager 的基础模型验收沿用）。
            splits += ("test",)
        tensors = read_tensors(manifest, splits)
        config, source = tensor_model_config(args, checkpoint, tensor_shape(tensors), args.pretrained)
        model = init_model(config).to(device)
        if checkpoint is not None:
            load_weights(model, checkpoint)
        shape = (config["channel"], config["nt"], config["nc"])
        loaders = load_tensors(manifest, tensors, shape, args.batch_size, args.workers, pin)
        del tensors
        metadata["model_config"] = config
        logged.update(config)
    logged.update(metadata)

    out = Path(args.output_root) / args.exp_name
    out.mkdir(parents=True, exist_ok=False)
    checkpoints = out / "checkpoints"
    checkpoints.mkdir()
    setup_logging(str(out))
    if not parcel_feedback:
        logger.info("Tensor model configuration from %s: %s", source, config)
    (out / "args.json").write_text(json.dumps(logged, indent=2), encoding="utf-8")

    criterion = nn.MSELoss()
    history = []
    if not args.evaluate:
        decay, no_decay = [], []
        for name, param in model.named_parameters():
            group = no_decay if param.ndim == 1 or name.endswith(".bias") else decay
            group.append(param)
        optimizer = torch.optim.AdamW([{"params": decay, "weight_decay": args.weight_decay},
                                       {"params": no_decay, "weight_decay": 0.}], lr=args.lr_init)
        steps_per_epoch = len(loaders["train"])
        steps = args.epochs * steps_per_epoch
        warmup_steps = (.1 * steps if args.warmup_epochs is None else
                        args.warmup_epochs * steps_per_epoch)
        scheduler = (FakeLR(optimizer) if args.scheduler == "const" else
                     WarmUpCosineAnnealingLR(optimizer, steps, warmup_steps, eta_min=args.lr_min))
        trainer = Trainer(model, device, optimizer, criterion, scheduler, checkpoints,
                          checkpoint_metadata=metadata)
        history = trainer.loop(args.epochs, loaders["train"], loaders["val"])
        load_weights(model, read_checkpoint(checkpoints / "best_nmse.pth"))

    split = "test" if "test" in loaders else "val"
    result = Tester(model, device, criterion)(loaders[split])
    result["split"] = split
    logger.info("Final %s: %s", split, result)
    (out / "history.json").write_text(json.dumps(history, indent=2), encoding="utf-8")
    (out / "metrics.json").write_text(json.dumps(result, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
