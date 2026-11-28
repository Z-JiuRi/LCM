"""使用原有单张量输入或地块清单运行 CSI 基础训练与评估。"""

import json
from pathlib import Path

import numpy as np
import torch
from torch import nn

from dataloader import MyDataLoader
from dataloader.manifest import load_manifest
from models.feedback import FeedbackModel
from utils import (FakeLR, Tester, Trainer, WarmUpCosineAnnealingLR, init_device,
                   init_model, load_checkpoint, logger, setup_logging)
from utils.feedback_config import resolve_feedback_config
from utils.parser import legacy_args_record, parse_args


def main(argv=None):
    args = parse_args(argv)
    device, pin = init_device(args)
    feedback_metadata = None
    if args.data_manifest:
        config, checkpoint = resolve_feedback_config(args)
        splits = ("test",) if args.evaluate else ("train", "val")
        loaders, manifest, data_counts, frequency_grid = load_manifest(
            args.data_manifest, splits, config.nt, config.nc, args.batch_size, args.workers, pin,
        )
        if checkpoint is not None and checkpoint.get("frequency_grid_hz") is not None:
            if frequency_grid is None or not np.allclose(
                checkpoint["frequency_grid_hz"], frequency_grid, rtol=1e-8, atol=1e-8,
            ):
                raise ValueError("frequency grid is missing or differs from the checkpoint")
        model = FeedbackModel(config).to(device)
        if checkpoint is not None:
            model.load_state_dict(checkpoint["state_dict"], strict=True)
        feedback_metadata = {
            "feedback_config": config.as_spec(),
            "manifest_text": manifest,
            "data_counts": data_counts,
            "frequency_grid_hz": frequency_grid,
        }
    else:
        model = init_model(args).to(device)
        train, val, test = MyDataLoader(args.train_path, args.val_path, args.test_path,
                                        args.batch_size, args.workers, pin,
                                        channel=args.channel, nt=args.nt, nc=args.nc)()
        loaders = {"train": train, "val": val, "test": test}

    out = Path(args.output_root) / args.exp_name
    out.mkdir(parents=True, exist_ok=False)
    checkpoints = out / "checkpoints"
    checkpoints.mkdir()
    setup_logging(str(out))
    if feedback_metadata:
        logged = dict(vars(args))
        for key in ("encoder", "decoder", "cr"):
            logged.pop(key)
        logged.update(feedback_metadata)
    else:
        logged = legacy_args_record(args)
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
        steps = args.epochs * len(loaders["train"])
        scheduler = (FakeLR(optimizer) if args.scheduler == "const" else
                     WarmUpCosineAnnealingLR(optimizer, steps, .1 * steps, eta_min=5e-5))
        trainer = Trainer(model, device, optimizer, criterion, scheduler, checkpoints,
                          checkpoint_metadata=feedback_metadata)
        history = trainer.loop(args.epochs, loaders["train"], loaders["val"])
        load_checkpoint(model, checkpoints / "best_nmse.pth")

    split = "val" if args.data_manifest and not args.evaluate else "test"
    result = Tester(model, device, criterion)(loaders[split])
    if feedback_metadata:
        result["split"] = split
    logger.info("Final %s: %s", split, result)
    (out / "history.json").write_text(json.dumps(history, indent=2), encoding="utf-8")
    (out / "metrics.json").write_text(json.dumps(result, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
