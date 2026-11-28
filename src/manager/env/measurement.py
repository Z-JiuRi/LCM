"""测量模型的纯函数：噪声、测量误差、普通输入、参考标签、波束、导频探测与效用估计。

所有随机量都用 derive_seed 从 (根种子, 回合, 用户, 用途, 来源, 机会) 派生，
因此结果与调用顺序、分批方式和策略种类无关，不同策略可以在完全相同的测量上配对比较。
"""

import hashlib
import json

import numpy as np

from ..core.checks import as_row_ids, require_shape
from ..core.constants import CHANNELS, NC, NT, TRANSFORM_ID
from ..core.types import ManagerError, MeasuredBatch, ReferenceBatch
from .transforms import observed_scale, to_network


def derive_seed(root_seed, episode, row, purpose, source, opportunity):
    """用 SHA-256 从固定键派生 64 位种子（不依赖 Python 进程随机哈希）。"""
    payload = json.dumps(
        [int(root_seed), str(episode), int(row), str(purpose), str(source), str(opportunity)],
        separators=(',', ':'),
        ensure_ascii=False,
    )
    return int.from_bytes(hashlib.sha256(payload.encode()).digest()[:8], 'little')


def fit_noise_reference(base_h):
    """基础训练信道中复元素功率的中位数，作为全局噪声参考功率。

    分块计算以限制内存；只在离线基础数据上计算，不用目标地块调噪声。
    """
    h = np.asarray(base_h)
    if h.ndim == 4 and h.shape[1] == 1:
        h = h[:, 0]
    require_shape('base_h', h, (None, NT, NC))
    if not len(h):
        raise ManagerError('insufficient_users', 'No base training channels')
    powers = np.empty(h.size, dtype=np.float64)
    chunk_users = 256  # 每块用户数，限制 float64 中间内存
    for start in range(0, len(h), chunk_users):
        chunk = h[start : start + chunk_users].astype(np.complex128)
        offset = start * NT * NC
        powers[offset : offset + chunk.size] = (abs(chunk) ** 2).ravel()
    power = float(np.median(powers, overwrite_input=True))
    if not np.isfinite(power) or power <= 0:
        raise ManagerError('invalid_input', 'Base noise-reference power must be positive')
    return power


def sample_noise(shape, variance, seed):
    """方差为 variance 的复高斯噪声（实部、虚部各 variance/2）；variance=0 返回全 0。"""
    if not np.isfinite(variance) or variance < 0:
        raise ManagerError('invalid_input', 'Noise variance must be finite and nonnegative')
    rng = np.random.default_rng(seed)
    return (
        (rng.standard_normal(shape) + 1j * rng.standard_normal(shape)) * np.sqrt(variance / 2)
    ).astype(np.complex64)


def apply_measurement_error(h, source_spec, noise):
    """测量模型 Y = C·H + E：C 作用在天线维（默认单位阵），E 为加性噪声。"""
    h, noise = np.asarray(h), np.asarray(noise)
    require_shape('h', h, (None, NT, NC))
    require_shape('noise', noise, h.shape)
    spec = source_spec or {}
    matrix = np.asarray(spec.get('matrix', spec.get('C', np.eye(NT))))
    require_shape('source transform', matrix, (NT, NT))
    return (np.einsum('ab,nbk->nak', matrix, h) + noise).astype(np.complex64)


def _id(kind, rows, source, key, window=0):
    """由行号、来源、key、窗口生成短哈希 ID，形如 "<kind>-<24位十六进制>"。"""
    return (
        kind
        + '-'
        + hashlib.sha256(
            json.dumps(
                [np.asarray(rows).tolist(), str(source), str(key), int(window)],
                separators=(',', ':'),
            ).encode()
        ).hexdigest()[:24]
    )


def _measurement(h, rows, source, key, variance, seed, episode, purpose, source_spec):
    """对每个用户独立派生噪声后施加测量误差。"""
    noise = (
        np.stack(
            [
                sample_noise(
                    (NT, NC), variance, derive_seed(seed, episode, row, purpose, source, key)
                )
                for row in rows
            ]
        )
        if len(rows)
        else np.empty((0, NT, NC), np.complex64)
    )
    return apply_measurement_error(h, source_spec, noise)


def make_input(
    h, rows, source, key, *, variance=0.0, seed=0, episode='', window=0, source_spec=None
):
    """一次普通测量：加噪 → 用测量自身 RMS 定尺度 → 变换到网络坐标。"""
    if source not in ('A', 'B') or not isinstance(key, str):
        raise ManagerError('invalid_input', 'Unknown source or nonstring measurement key')
    rows = as_row_ids(rows)
    require_shape('input h', h, (len(rows), NT, NC))
    measured = _measurement(h, rows, source, key, variance, seed, episode, 'input', source_spec)
    scales = observed_scale(measured)
    return MeasuredBatch(
        _id('input', rows, source, f'{episode}:{key}', window),
        rows,
        to_network(measured, scales),
        scales,
        source,
        window,
        TRANSFORM_ID,
    )


def make_reference(
    h,
    input_batch,
    source,
    purpose,
    key,
    *,
    variance=0.0,
    seed=0,
    episode='',
    window=0,
    source_spec=None,
):
    """对同一输入批再测一次参考标签。

    参考噪声方差为普通输入的一半；标签用输入批的尺度变换，因此可以直接与输入 x 比较。
    """
    if source not in ('A', 'B') or not isinstance(key, str):
        raise ManagerError('invalid_input', 'Unknown source or nonstring measurement key')
    if purpose not in ('train', 'audit', 'repair'):
        raise ManagerError('invalid_input', 'References only support train/audit/repair')
    if input_batch.transform_id != TRANSFORM_ID:
        raise ManagerError('incompatible_model', 'Unsupported input transform')
    rows = as_row_ids(input_batch.rows)
    require_shape('reference h', h, (len(rows), NT, NC))
    # variance 是普通输入的噪声方差；参考标签的方差取一半
    measured = _measurement(
        h, rows, source, key, variance / 2, seed, episode, 'reference-' + purpose, source_spec
    )
    return ReferenceBatch(
        _id('reference', rows, source, f'{episode}:{purpose}:{key}', window),
        rows,
        to_network(measured, input_batch.scales),
        source,
        purpose,
        input_batch.batch_id,
        window,
    )


def beam_from_csi(hhat):
    """由重建信道得到每个子载波的单位范数波束（共轭归一化）；零向量时用第一根天线。"""
    hhat = np.asarray(hhat)
    require_shape('hhat', hhat, (None, NT, NC))
    norms = np.sqrt(np.sum(abs(hhat.astype(np.complex128)) ** 2, axis=1, keepdims=True))
    beams = np.zeros(hhat.shape, dtype=np.complex128)
    np.divide(np.conj(hhat), norms, out=beams, where=norms > 0)
    beams[:, 0, :] = np.where(norms[:, 0, :] == 0, 1.0, beams[:, 0, :])
    return beams.astype(np.complex64)


def simulate_probe(h, beams, tones, symbols, noise_power, key):
    """用 [旧, 新] 两个波束在选定频点上发送已知导频，返回有噪接收信号。

    y = Σ_天线 H·w + 噪声，单位发射功率、导频符号为 1；输出 [N, 2, 频点数, 符号数]。
    """
    h, beams, tones = np.asarray(h), np.asarray(beams), np.asarray(tones)
    require_shape('probe h', h, (None, NT, NC))
    require_shape('beams', beams, (len(h), CHANNELS, NT, NC))
    if (
        tones.ndim != 1
        or not np.issubdtype(tones.dtype, np.integer)
        or not len(tones)
        or len(np.unique(tones)) != len(tones)
        or np.any(tones < 0)
        or np.any(tones >= NC)
    ):
        raise ManagerError('invalid_input', 'Invalid preselected probe tones')
    if type(symbols) is not int or symbols <= 0:
        raise ManagerError('invalid_input', 'Invalid pilot symbol count')
    norms = np.sum(abs(beams.astype(np.complex128)) ** 2, axis=2)
    if not np.allclose(norms, 1.0, rtol=1e-5, atol=1e-6):
        raise ManagerError('invalid_input', 'Probe beams must have unit antenna norm')
    signal = np.sum(h[:, None, :, :] * beams, axis=2)[:, :, tones]
    seed = derive_seed(0, '', 0, 'probe', '', key)
    noise = sample_noise((len(h), 2, len(tones), symbols), noise_power, seed)
    return (signal[..., None] + noise).astype(np.complex64)


def estimate_probe_quality(received, noise_power):
    """只根据有噪接收估计每个用户、每个波束的效用 [N, 2]。

    对导频取平均估计信号幅度，扣除均值中的残余噪声功率（负值截为 0），
    再计算 log2(1 + 信号功率/噪声功率) 并在频点上平均。该估计有偏，需开发阶段校准。
    """
    received = np.asarray(received)
    require_shape('received', received, (None, 2, None, None))
    if (
        not np.isfinite(noise_power)
        or noise_power <= 0
        or received.shape[2] == 0
        or received.shape[3] == 0
    ):
        raise ManagerError('invalid_input', 'Positive data noise and nonempty probes required')
    # 用重复导频的均值估计信号幅度，而不是直接平均含噪功率
    means = np.mean(received.astype(np.complex128), axis=-1)
    signal_power = np.maximum(abs(means) ** 2 - noise_power / received.shape[-1], 0.0)
    return np.mean(np.log2(1.0 + signal_power / noise_power), axis=-1, dtype=np.float64)
