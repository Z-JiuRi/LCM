"""原 UniversalCSI 的 NMSE 统计：累计误差平方和与信号功率和，最后换算成 dB。"""

import torch

__all__ = ['AverageMeter', 'evaluator', 'nmse_from_sums']


class AverageMeter(object):
    """记录一个指标的当前值、累计和与平均值。"""
    def __init__(self, name):
        self.reset()
        self.val = 0
        self.avg = 0
        self.sum = 0
        self.count = 0
        self.name = name

    def reset(self):
        self.val = 0
        self.avg = 0
        self.sum = 0
        self.count = 0

    def update(self, val, n=1):
        self.val = val
        self.sum += val * n
        self.count += n
        self.avg = self.sum / self.count

    def __repr__(self):
        return f"==> For {self.name}: sum={self.sum}; avg={self.avg}"


def evaluator(sparse_pred, sparse_gt):
    """返回一个 batch 的 (误差平方和, 信号功率和)，供跨 batch 累计。"""

    with torch.no_grad():
        # # De-centralize
        # sparse_gt = sparse_gt - 0.5
        # sparse_pred = sparse_pred - 0.5

        # Calculate the NMSE
        power_gt = sparse_gt[:, 0, :, :] ** 2 + sparse_gt[:, 1, :, :] ** 2
        difference = sparse_gt - sparse_pred
        mse = difference[:, 0, :, :] ** 2 + difference[:, 1, :, :] ** 2
        error_sum = mse.sum()
        power_sum = power_gt.sum()

        return error_sum, power_sum


def nmse_from_sums(error_sum, power_sum):
    """由累计的误差和与功率和计算 NMSE（dB）。"""
    with torch.no_grad():
        return 10 * torch.log10(error_sum / power_sum.clamp_min(1e-12))
