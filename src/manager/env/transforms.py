"""物理信道与网络输入之间的可逆变换（预处理编号 angle_delay_observed_rms_v1）。

正变换：H / 尺度 → 子载波 ifftshift → 子载波维单位化 IFFT（时延域）→ 天线维 FFT（角度域）
→ 拆成实部/虚部两通道。逆变换完全对称。在线时尺度只能取自测量自身的 RMS，不能用准确 H。
"""

import numpy as np

from ..core.checks import require_shape
from ..core.constants import CHANNELS, NC, NT
from ..core.types import ManagerError


def observed_scale(measured):
    """每个用户测量值的 RMS，形状 [N,1,1]；为 0 或非有限时报错。"""
    measured = np.asarray(measured)
    require_shape('measured', measured, (None, NT, NC))
    scale = np.sqrt(
        np.mean(abs(measured.astype(np.complex128)) ** 2, axis=(1, 2), keepdims=True)
    ).astype(np.float32)
    if np.any(scale <= 0) or not np.isfinite(scale).all():
        raise ManagerError('invalid_input', 'Zero or invalid observed RMS')
    return scale


def _check_scale(scale, n):
    """检查尺度形状为 [n,1,1] 且全部为正。"""
    scale = np.asarray(scale)
    require_shape('scale', scale, (n, 1, 1))
    if np.any(scale <= 0):
        raise ManagerError('invalid_input', 'Scale must be positive')
    return scale


def to_network(h, scale):
    """物理信道 complex[N,NT,NC] → 网络输入 float32[N,2,NT,NC]（角度-时延域，按尺度归一化）。"""
    h = np.asarray(h)
    require_shape('h', h, (None, NT, NC))
    scale = _check_scale(scale, len(h))
    z = np.fft.fft(
        np.fft.ifft(np.fft.ifftshift(h / scale, axes=-1), axis=-1, norm='ortho'),
        axis=-2,
        norm='ortho',
    )
    x = np.ascontiguousarray(np.stack((z.real, z.imag), axis=1), dtype=np.float32)
    require_shape('network input', x, (len(h), CHANNELS, NT, NC))
    return x


def to_physical(x, scale):
    """网络输出 float32[N,2,NT,NC] → 物理信道 complex64[N,NT,NC]（乘回尺度）。"""
    x = np.asarray(x)
    require_shape('x', x, (None, CHANNELS, NT, NC))
    scale = _check_scale(scale, len(x))
    z = x[:, 0].astype(np.float64) + 1j * x[:, 1]
    h = (
        np.fft.fftshift(
            np.fft.fft(np.fft.ifft(z, axis=-2, norm='ortho'), axis=-1, norm='ortho'), axes=-1
        )
        * scale
    )
    result = np.ascontiguousarray(h, dtype=np.complex64)
    require_shape('physical reconstruction', result, (len(x), NT, NC))
    return result
