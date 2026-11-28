"""模拟器私有的事件脚本：决定"什么时候、对哪类测量"注入共同偏差、标签噪声或污染。

事件参数只由 Simulator 持有，工具、策略和公共日志都看不到；它们只能看到被事件改变后的测量值。
支持的事件（配置 `event.kind`）：

- normal：无事件。
- shared_bias：A、B 两个来源共享同一组天线相位偏差，声明"独立来源"也消除不了这类共同误差。
- label_noise：训练参考标签的噪声方差乘以 `label_noise_multiplier`。
- pollution：按 `pollution_fraction` 比例污染训练参考标签，
  扰动范数为标签范数的 `pollution_norm` 倍。
- unavailable：`unavailable_source` 指定的来源无法提供参考标签。

除 unavailable 外，事件只在服务窗口 >= `start_window` 后生效。
"""

import numpy as np

from ..core.constants import DEFAULT_EVENT_START_WINDOW, NT
from ..core.types import ManagerError, ReferenceBatch
from .measurement import derive_seed


class EventScript:
    """一个回合的事件脚本；所有随机量由 (根种子, 地块, 用户, 用途) 派生，与调用顺序无关。"""

    def __init__(self, spec, seed, parcel_id):
        spec = dict(spec or {'kind': 'normal'})
        self.kind = spec.get('kind', 'normal')
        self.start_window = int(spec.get('start_window', DEFAULT_EVENT_START_WINDOW))
        self._spec = spec
        self._seed = seed
        self._parcel_id = parcel_id

    def active(self, window):
        """窗口是否已进入事件期。"""
        return window >= self.start_window

    def check_source_available(self, source):
        """unavailable 事件：被禁用的来源直接失败，且在读取信道之前失败。"""
        if self.kind == 'unavailable' and source == self._spec.get('unavailable_source', 'B'):
            raise ManagerError('io_error', 'Requested reference source unavailable')

    def source_spec(self, window):
        """返回测量误差描述 {'matrix': C}；无共同偏差时返回空字典（等价于单位阵）。"""
        if self.kind != 'shared_bias' or not self.active(window):
            return {}
        # A、B 共用同一个种子，所以两个来源得到完全相同的相位偏差。
        rng = np.random.default_rng(
            derive_seed(self._seed, self._parcel_id, 0, 'shared-bias', '', 'fixed')
        )
        std = float(self._spec.get('phase_std_deg', 30.0))
        if not np.isfinite(std) or std < 0:
            raise ManagerError('invalid_input', 'Invalid shared phase spread')
        return {'matrix': np.diag(np.exp(1j * rng.normal(0, np.deg2rad(std), NT)))}

    def label_variance(self, purpose, window, variance):
        """label_noise 事件：只放大训练参考标签的噪声方差。"""
        if self.kind != 'label_noise' or purpose != 'train' or not self.active(window):
            return variance
        multiplier = float(self._spec.get('label_noise_multiplier', 10.0))
        if not np.isfinite(multiplier) or multiplier < 0:
            raise ManagerError('invalid_input', 'Invalid label noise multiplier')
        return variance * multiplier

    def corrupt_labels(self, ref, source, window):
        """pollution 事件：按用户独立抽签，被选中的训练标签叠加固定范数的随机扰动。"""
        if self.kind != 'pollution' or ref.purpose != 'train' or not self.active(window):
            return ref
        fraction = float(self._spec.get('pollution_fraction', 0.25))
        magnitude = float(self._spec.get('pollution_norm', 2.0))
        if not 0 <= fraction <= 1 or not np.isfinite(magnitude) or magnitude < 0:
            raise ManagerError('invalid_input', 'Invalid pollution parameters')
        target = ref.target.copy()
        for i, row in enumerate(ref.rows):
            rng = np.random.default_rng(
                derive_seed(self._seed, self._parcel_id, row, 'pollution', source, 'fixed')
            )
            if rng.random() < fraction:
                delta = rng.standard_normal(target[i].shape)
                delta *= magnitude * np.linalg.norm(target[i]) / np.linalg.norm(delta)
                target[i] += delta.astype(np.float32)
        return ReferenceBatch(
            ref.reference_id,
            ref.rows,
            target,
            ref.source,
            ref.purpose,
            ref.input_id,
            ref.collected_window,
        )
