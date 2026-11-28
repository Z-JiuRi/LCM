"""私有评分：用准确 H 评价实际服务效果。只在离线或私有日志中使用，绝不回传给策略。"""

import numpy as np

from ..core.types import ManagerError
from ..env.measurement import beam_from_csi


def nmse_by_user(hhat, h):
    """每个用户的物理域 NMSE = ||Ĥ - H||² / ||H||²；信道能量为 0 时报错。"""
    hhat, h = np.asarray(hhat, np.complex128), np.asarray(h, np.complex128)
    if h.shape != hhat.shape or not np.isfinite(hhat).all() or not np.isfinite(h).all():
        raise ManagerError('nonfinite', 'Invalid scoring channels')
    power = np.sum(abs(h) ** 2, axis=(1, 2))
    if np.any(power <= 0):
        raise ManagerError('invalid_input', 'Zero-power scoring channel')
    return np.sum(abs(hhat - h) ** 2, axis=(1, 2)) / power


def rate_proxy(hhat, h, tx_power, noise_power):
    """速率代理：按重建信道选单位波束，在真实信道上求各子载波 log2(1+SNR) 的平均。

    假设无干扰，不是编码后的实际吞吐。
    """
    if tx_power <= 0 or noise_power <= 0:
        raise ManagerError('invalid_input', 'Invalid data power')
    beam = beam_from_csi(hhat)
    gain = abs(np.sum(np.asarray(h, np.complex128) * beam, axis=1)) ** 2
    return np.mean(np.log2(1 + tx_power * gain / noise_power), axis=1)


def score_service(record, physical_h, baseline_hhat):
    """一个服务窗口的私有分数：活动模型与冻结基础模型在同一批用户、同一测量上的速率差和 NMSE。"""
    active = record['reconstruction']
    u = rate_proxy(active, physical_h, 1.0, record['noise_power'])
    base = rate_proxy(baseline_hhat, physical_h, 1.0, record['noise_power'])
    nmse = nmse_by_user(active, physical_h)
    power = np.sum(abs(np.asarray(physical_h, np.complex128)) ** 2, axis=(1, 2))
    return {
        'window': record['window'],
        'domain': record['domain'],
        'active_id': record['active_id'],
        'rows': np.asarray(record['rows']).tolist(),
        'users': len(u),
        'rate_mean': float(np.mean(u)),
        'base_rate_mean': float(np.mean(base)),
        'signed_service_gain': float(np.mean(u - base)),
        'global_nmse': float(np.sum(nmse * power) / np.sum(power)),
        'mean_user_nmse': float(np.mean(nmse)),
    }
