"""基础重建训练与测试循环（已删除 adapter / 教师损失）。

最佳权重按验证集 NMSE 选择并保存为 checkpoints/best_nmse.pth；测试集只在训练结束后评估一次。
"""
from pathlib import Path
import json
import torch
from .statics import evaluator, nmse_from_sums
from .logger import logger


class Tester:
    """在给定数据上计算平均损失与 NMSE（dB）。"""

    def __init__(self, model, device, criterion):
        self.model, self.device, self.criterion = model, device, criterion

    @torch.no_grad()
    def __call__(self, loader):
        self.model.eval()
        error = torch.zeros((), device=self.device)
        power = torch.zeros((), device=self.device)
        loss_sum, count = 0., 0
        for batch in loader:
            x = batch[0].to(self.device)
            y = self.model(x)
            loss = self.criterion(y, x)
            if not torch.isfinite(loss):
                raise FloatingPointError('Nonfinite evaluation loss')
            e, p = evaluator(y, x); error += e; power += p
            loss_sum += float(loss) * len(x); count += len(x)
        if count == 0:
            raise ValueError('Empty evaluation dataset')
        return {'mse': loss_sum / count, 'nmse_db': float(nmse_from_sums(error, power)), 'samples': count}


class Trainer:
    """逐轮训练并在验证集上选最佳 NMSE 权重。"""

    def __init__(self, model, device, optimizer, criterion, scheduler, save_path):
        self.model, self.device, self.optimizer = model, device, optimizer
        self.criterion, self.scheduler = criterion, scheduler
        self.save_path = Path(save_path)

    def loop(self, epochs, train_loader, val_loader):
        best = float('inf'); history = []
        tester = Tester(self.model, self.device, self.criterion)
        for epoch in range(1, epochs + 1):
            self.model.train(); total, count, steps = 0., 0, 0
            for batch in train_loader:
                x = batch[0].to(self.device)
                self.optimizer.zero_grad(set_to_none=True)
                loss = self.criterion(self.model(x), x)
                if not torch.isfinite(loss):
                    raise FloatingPointError('Nonfinite training loss')
                loss.backward(); self.optimizer.step(); self.scheduler.step()
                total += float(loss.detach()) * len(x); count += len(x); steps += 1
            if not count:
                raise ValueError('Empty training dataset')
            val = tester(val_loader)
            record = {'epoch': epoch, 'train_mse': total / count, 'steps': steps, 'validation': val}
            history.append(record); logger.info(json.dumps(record))
            if val['nmse_db'] < best:
                best = val['nmse_db']
                torch.save({'epoch': epoch, 'state_dict': self.model.state_dict(),
                            'optimizer': self.optimizer.state_dict(),
                            'scheduler': self.scheduler.state_dict(),
                            'best_nmse': {'nmse': best, 'epoch': epoch},
                            'selection_split': 'validation'}, self.save_path / 'best_nmse.pth')
        return history
