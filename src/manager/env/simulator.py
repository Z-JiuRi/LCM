"""数据与模拟环境层的唯一入口：持有准确信道 H 和事件脚本，只向外提供"测量"。

对外的三个在线接口：
- input_for：普通服务输入（带测量噪声的 CSI，已变换到网络坐标）。
- reference_for：参考标签（再测一次，噪声方差减半；可能被事件脚本改动）。
- probe_for：用旧/新两个波束做有噪导频探测，返回接收信号而不是准确速率。

另有两个只给离线校准用的接口（offline_physical、probe_noise_power），在线工具不得调用。
这是接口边界而不是安全沙箱：同进程代码技术上仍可访问私有属性。
"""

import numpy as np

from ..core.checks import as_row_ids, require_shape
from ..core.constants import CHANNELS, DOMAINS, NC, NT, REFERENCE_PURPOSES, SOURCES
from ..core.types import ManagerError, MeasuredBatch, ProbeBatch
from .events import EventScript
from .measurement import _id, derive_seed, make_input, make_reference, simulate_probe


class Simulator:
    def __init__(self, store, plan, event_spec, noise_cfg):
        """
        store：ParcelStore（只读物理信道）；plan：EpisodePlan（本回合预分配的用户）。
        event_spec：配置中的 event 字典（可含 start_window）。
        noise_cfg：reference_power / measurement_variance / probe_noise_power / seed。
        """
        self._store, self._plan = store, plan
        self._noise = dict(noise_cfg)
        for name in ('reference_power', 'measurement_variance', 'probe_noise_power'):
            value = self._noise.get(name, 0.0)
            if not np.isfinite(value) or value < 0:
                raise ManagerError('invalid_input', 'Invalid ' + name)
        self._seed = int(self._noise.get('seed', 0))
        self._events = EventScript(event_spec, self._seed, plan.parcel_id)
        # 已发出的普通输入，参考标签必须绑定其中之一（保证同一输入尺度）。
        self._inputs = {}
        # 本回合允许被测量的全部用户；计划之外的行号一律拒绝。
        self._allowed = set()
        for name in (
            'train',
            'audit',
            'target_service',
            'retained_service',
            'target_post',
            'retained_post',
        ):
            self._allowed.update(getattr(plan, name).rows.tolist())
        for name in ('target_validation', 'retained_validation'):
            for pool in getattr(plan, name):
                self._allowed.update(pool.rows.tolist())

    # ------------------------------------------------------------------ 在线接口

    def input_for(self, rows, key, window=0, source='A'):
        """对计划内用户做一次普通测量；同一 (用户, key) 的噪声与调用顺序无关。"""
        if not isinstance(key, str):
            raise ManagerError('invalid_input', 'Measurement key must be a string')
        if source not in SOURCES:
            raise ManagerError('invalid_input', 'Unknown measurement source')
        rows = as_row_ids(rows)
        if not set(rows).issubset(self._allowed):
            raise ManagerError('split_mismatch', 'Input rows not allocated by episode')
        batch = make_input(
            self._store.read_physical(rows),
            rows,
            source,
            key,
            variance=self._noise.get('measurement_variance', 0.0),
            seed=self._seed,
            episode=self._plan.parcel_id,
            window=window,
            source_spec=self._events.source_spec(window),
        )
        self._inputs[batch.batch_id] = batch
        return batch

    def subset_input(self, parent_id, rows, suffix):
        """从已有输入中取出部分用户，保留原 x 与尺度，登记为 `父ID:suffix`。

        repair 复测只换标签、不重新采普通输入；子批次 ID 带父 ID 前缀，
        audit.replace_references 据此确认复测标签确实属于原训练输入。
        """
        if parent_id not in self._inputs:
            raise ManagerError('invalid_input', 'Unknown parent input batch')
        if not isinstance(suffix, str) or not suffix or ':' in suffix:
            raise ManagerError('invalid_input', 'Subset suffix must be a plain non-empty string')
        parent = self._inputs[parent_id]
        rows = as_row_ids(rows)
        mask = np.isin(parent.rows, rows)
        if int(mask.sum()) != len(rows):
            raise ManagerError('split_mismatch', 'Subset rows are not all in the parent input')
        subset = MeasuredBatch(
            f'{parent_id}:{suffix}',
            parent.rows[mask],
            parent.x[mask],
            parent.scales[mask],
            parent.source,
            parent.collected_window,
            parent.transform_id,
        )
        self._inputs[subset.batch_id] = subset
        return subset

    def reference_for(self, input_id, source, purpose, key, window=0):
        """为已发出的输入再测一次参考标签；audit 只能用审计用户，train/repair 只能用训练用户。"""
        if input_id not in self._inputs:
            raise ManagerError('invalid_input', 'Unknown input batch')
        batch = self._inputs[input_id]
        if purpose not in REFERENCE_PURPOSES:
            raise ManagerError('invalid_input', 'Unknown reference purpose')
        allowed = self._plan.audit.rows if purpose == 'audit' else self._plan.train.rows
        if not set(batch.rows).issubset(allowed):
            raise ManagerError('split_mismatch', 'Reference purpose conflicts with allocated users')
        if window < batch.collected_window:
            raise ManagerError('stale_evidence', 'Reference predates its input')
        self._events.check_source_available(source)
        variance = self._events.label_variance(
            purpose, window, self._noise.get('measurement_variance', 0.0)
        )
        ref = make_reference(
            self._store.read_physical(batch.rows),
            batch,
            source,
            purpose,
            key,
            variance=variance,
            seed=self._seed,
            episode=self._plan.parcel_id,
            window=window,
            source_spec=self._events.source_spec(window),
        )
        return self._events.corrupt_labels(ref, source, window)

    def probe_for(self, request, beams):
        """按锁定的 ProbeRequest 发射 [旧, 新] 两个波束，返回有噪接收信号（不含准确 SNR）。"""
        rows = as_row_ids(request.rows)
        if request.domain not in DOMAINS or request.purpose not in (
            'validate',
            'post',
            'postcheck',
        ):
            raise ManagerError('invalid_input', 'Unsupported probe domain/purpose')
        if len(request.models) != 2:
            raise ManagerError('invalid_input', 'Probe requires locked old and new models')
        if request.purpose == 'validate':
            pools = getattr(self._plan, request.domain + '_validation')
            if not any(set(rows).issubset(pool.rows) for pool in pools):
                raise ManagerError(
                    'split_mismatch', 'Probe users not in a single validation allocation'
                )
        elif not set(rows).issubset(getattr(self._plan, request.domain + '_post').rows):
            raise ManagerError('split_mismatch', 'Postcheck users not allocated')
        beams = np.asarray(beams)
        # 兼容 [2,N,NT,NC]（先旧后新）的写法，统一转成 [N,2,NT,NC]。
        if (
            isinstance(beams, np.ndarray)
            and beams.shape == (2, len(rows), NT, NC)
            and beams.shape != (len(rows), CHANNELS, NT, NC)
        ):
            beams = beams.transpose(1, 0, 2, 3)
        require_shape('beams', beams, (len(rows), CHANNELS, NT, NC))
        h = self._store.read_physical(rows)
        noise = self._noise.get('probe_noise_power', 0.0)
        # 每个用户单独派生种子，调用方怎样分批、排序都不改变样本。
        received = []
        for i, row in enumerate(rows):
            key = derive_seed(
                self._seed,
                self._plan.parcel_id,
                row,
                request.purpose,
                request.domain,
                request.opportunity_id,
            )
            received.append(
                simulate_probe(
                    h[i : i + 1], beams[i : i + 1], request.tones, request.symbols, noise, key
                )[0]
            )
        hashes = tuple(getattr(model, 'decoder_hash', str(model)) for model in request.models)
        receipt = _id('probe', rows, request.domain, request.opportunity_id)
        return ProbeBatch(
            np.asarray(received, dtype=np.complex64),
            rows,
            np.asarray(request.tones, dtype=np.int64),
            hashes,
            noise,
            receipt,
        )

    # ------------------------------------------------------------------ 仅离线校准

    def offline_physical(self, rows):
        """离线校准专用：返回准确信道。在线工具、策略禁止调用。"""
        return self._store.read_physical(rows)

    @property
    def probe_noise_power(self):
        """离线校准专用：探测噪声功率（在线工具通过 ProbeBatch.noise_power 获得）。"""
        return float(self._noise.get('probe_noise_power', 0.0))
