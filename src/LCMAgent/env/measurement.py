"""固定频率网格的波束、带噪导频测量与空间块配对检验。"""

import hashlib
import json

import numpy as np

NT, NC = 32, 64


def _require_shape(name, array, shape):
    """校验数组形状和数值，None 允许该维度取任意长度。"""
    a = np.asarray(array)
    if a.ndim != len(shape) or any(s is not None and n != s for n, s in zip(a.shape, shape)):
        raise ValueError(f'{name}: expected {shape}, got {a.shape}')
    if not np.isfinite(a).all():
        raise ValueError(f"{name}: nonfinite values")


def derive_seed(root_seed, episode, row, purpose, source, opportunity):
    """用 SHA-256 从固定键派生 64 位种子（不依赖 Python 进程随机哈希）。"""
    payload = json.dumps(
        [int(root_seed), str(episode), int(row), str(purpose), str(source), str(opportunity)],
        separators=(',', ':'),
        ensure_ascii=False,
    )
    return int.from_bytes(hashlib.sha256(payload.encode()).digest()[:8], 'little')


def sample_noise(shape, variance, seed):
    """方差为 variance 的复高斯噪声（实部、虚部各 variance/2）；variance=0 返回全 0。"""
    if not np.isfinite(variance) or variance < 0:
        raise ValueError('Noise variance must be finite and nonnegative')
    rng = np.random.default_rng(seed)
    return (
        (rng.standard_normal(shape) + 1j * rng.standard_normal(shape)) * np.sqrt(variance / 2)
    ).astype(np.complex64)


def beam_from_csi(hhat):
    """由重建信道得到每个子载波的单位范数波束（共轭归一化）；零向量时用第一根天线。"""
    hhat = np.asarray(hhat)
    _require_shape('hhat', hhat, (None, NT, NC))
    norms = np.sqrt(np.sum(abs(hhat.astype(np.complex128)) ** 2, axis=1, keepdims=True))
    beams = np.zeros(hhat.shape, dtype=np.complex128)
    np.divide(np.conj(hhat), norms, out=beams, where=norms > 0)
    beams[:, 0, :] = np.where(norms[:, 0, :] == 0, 1.0, beams[:, 0, :])
    return beams.astype(np.complex64)


def simulate_probe(h, beams, tones, symbols, noise_power, key):
    """用 [旧, 新] 两个波束在选定频点上发送已知导频，返回有噪接收信号。

    y = Σ_天线 H·w + 噪声，单位发射功率、导频符号为 1；输出 [N, 2, 频点数, 符号数]。
    """
    _require_shape('paired beams', beams, (len(h), 2, NT, NC))
    return simulate_link_pilots(h, beams, tones, symbols, noise_power, key)


def simulate_link_pilots(h, beams, tones, symbols, noise_power, key):
    """支持在役链路单波束测量与候选成对测量，分别计入相应预算。"""
    h, beams, tones = np.asarray(h), np.asarray(beams), np.asarray(tones)
    _require_shape('probe h', h, (None, NT, NC))
    _require_shape('beams', beams, (len(h), None, NT, NC))
    if (
        tones.ndim != 1
        or not np.issubdtype(tones.dtype, np.integer)
        or not len(tones)
        or len(np.unique(tones)) != len(tones)
        or np.any(tones < 0)
        or np.any(tones >= NC)
    ):
        raise ValueError('Invalid preselected probe tones')
    if type(symbols) is not int or symbols <= 0:
        raise ValueError('Invalid pilot symbol count')
    norms = np.sum(abs(beams.astype(np.complex128)) ** 2, axis=2)
    if not np.allclose(norms, 1.0, rtol=1e-5, atol=1e-6):
        raise ValueError('Probe beams must have unit antenna norm')
    signal = np.sum(h[:, None, :, :] * beams, axis=2)[:, :, tones]
    seed = derive_seed(0, '', 0, 'probe', '', key)
    noise = sample_noise((len(h), beams.shape[1], len(tones), symbols), noise_power, seed)
    return (signal[..., None] + noise).astype(np.complex64)


def estimate_probe_quality(received, noise_power):
    """只根据有噪接收估计每个用户、每个波束的效用 [N, 2]。

    对导频取平均估计信号幅度，扣除均值中的残余噪声功率（负值截为 0），
    再计算 log2(1 + 信号功率/噪声功率) 并在频点上平均。该估计有偏，需开发阶段校准。
    """
    _require_shape('paired received', received, (None, 2, None, None))
    return estimate_link_quality(received, noise_power)


def estimate_link_quality(received, noise_power):
    """由每条链路的有噪导频估计频点平均效用。"""
    received = np.asarray(received)
    _require_shape('received', received, (None, None, None, None))
    if (
        not np.isfinite(noise_power)
        or noise_power <= 0
        or received.shape[2] == 0
        or received.shape[3] == 0
    ):
        raise ValueError('Positive data noise and nonempty probes required')
    # 用重复导频的均值估计信号幅度，而不是直接平均含噪功率
    means = np.mean(received.astype(np.complex128), axis=-1)
    signal_power = np.maximum(abs(means) ** 2 - noise_power / received.shape[-1], 0.0)
    return np.mean(np.log2(1.0 + signal_power / noise_power), axis=-1, dtype=np.float64)


def bootstrap_interval(quality, seed, *, min_blocks, level):
    """对空间块成对重采样。以旧波束效用为分母，近零时返回未定区间。"""
    quality = np.asarray(quality, dtype=np.float64)
    _require_shape("block quality", quality, (None, 2))
    if np.any(quality < 0) or not 0 < level < 1:
        raise ValueError("invalid quality or confidence level")
    if len(quality) < min_blocks or quality[:, 0].mean() <= 1e-12:
        return None, None
    rng = np.random.default_rng(seed)
    effects = np.empty(1000)
    for i in range(len(effects)):
        sampled = quality[rng.integers(0, len(quality), size=len(quality))]
        previous = sampled[:, 0].mean()
        if previous <= 1e-12:
            return None, None
        effects[i] = (sampled[:, 1] - sampled[:, 0]).mean() / previous
    alpha = (1 - level) / 2
    low, high = np.quantile(effects, [alpha, 1 - alpha])
    return float(low), float(high)
