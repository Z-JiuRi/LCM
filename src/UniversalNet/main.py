"""UniversalNet 基础训练入口（从 UniversalCSI 移植，保留原目录结构与脚本式导入）。

由 scripts/train.sh、scripts/test.sh 在本目录下以 `python main.py` 方式调用，因此使用
`from dataloader import ...` 这种脚本式导入；manager 包只导入 models/，不经过这里。
流程：解析参数 → 建模型与数据 → AdamW 训练并按验证集 NMSE 选最佳权重 → 在 test 集上评估一次。
输出目录 <output_root>/<exp_name>/ 必须不存在：args.json、checkpoints/、history.json、metrics.json。
"""
import json
from pathlib import Path
import torch
from torch import nn
from dataloader import MyDataLoader
from utils.parser import parse_args
from utils import (logger, setup_logging, init_device, init_model, load_checkpoint,
                   Trainer, Tester, FakeLR, WarmUpCosineAnnealingLR)


def main():
    """训练（或 --evaluate 时只测试）一个 encoder/decoder 组合；不自动重跑或覆盖旧实验。"""
    args = parse_args()
    out = Path(args.output_root) / args.exp_name
    out.mkdir(parents=True, exist_ok=False)
    checkpoints = out / 'checkpoints'; checkpoints.mkdir()
    setup_logging(str(out))
    (out / 'args.json').write_text(json.dumps(vars(args), indent=2), encoding='utf-8')
    device, pin = init_device(args)
    model = init_model(args).to(device)
    train, val, test = MyDataLoader(args.train_path, args.val_path, args.test_path,
                                    args.batch_size, args.workers, pin,
                                    channel=args.channel, nt=args.nt, nc=args.nc)()
    criterion = nn.MSELoss()
    history = []
    if not args.evaluate:
        decay, no_decay = [], []
        for name, param in model.named_parameters():
            (no_decay if param.ndim == 1 or name.endswith('.bias') else decay).append(param)
        optimizer = torch.optim.AdamW([{'params': decay, 'weight_decay': args.weight_decay},
                                       {'params': no_decay, 'weight_decay': 0.}], lr=args.lr_init)
        steps = args.epochs * len(train)
        scheduler = (FakeLR(optimizer) if args.scheduler == 'const' else
                     WarmUpCosineAnnealingLR(optimizer, steps, .1 * steps, eta_min=5e-5))
        history = Trainer(model, device, optimizer, criterion, scheduler, checkpoints).loop(args.epochs, train, val)
        load_checkpoint(model, checkpoints / 'best_nmse.pth')
    result = Tester(model, device, criterion)(test)
    logger.info('Final test: %s', result)
    (out / 'history.json').write_text(json.dumps(history, indent=2), encoding='utf-8')
    (out / 'metrics.json').write_text(json.dumps(result, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
