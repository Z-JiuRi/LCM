"""标签审计：检查训练参考与输入是否配对、残差是否异常，并生成训练权重。

只使用测量数据（输入 x 与参考标签），不接触准确 H。独立审计用户只用于分布级检查，
绝不进入梯度；复测只替换已有训练用户的标签，不算新的独立用户。
"""

from dataclasses import dataclass

import numpy as np

from ..core.checks import as_row_ids, require_shape
from ..core.constants import CHANNELS, CODE_DIM, DEFAULT_REPAIR_USERS, NC, NT, TRANSFORM_ID
from ..core.thresholds import get_threshold
from ..core.types import AuditReport, ManagerError, ReferenceBatch, TrainingBatch


@dataclass(frozen=True)
class PairCheck:
    """配对检查结果。"""

    valid: bool
    users: int
    encoder_hash: str
    transform_id: str


def validate_pairs(feedback, references):
    """码字与参考标签必须逐用户、同顺序、同输入绑定，且 encoder/预处理身份完整。"""
    rows = as_row_ids(feedback.rows)
    if (
        not np.array_equal(rows, as_row_ids(references.rows))
        or feedback.input_id != references.input_id
    ):
        raise ManagerError(
            'split_mismatch', 'Feedback/reference user order or input binding differs'
        )
    if not feedback.encoder_hash or feedback.transform_id != TRANSFORM_ID:
        raise ManagerError(
            'incompatible_model', 'Missing encoder identity or unsupported transform'
        )
    require_shape('codes', feedback.codes, (len(rows), CODE_DIM))
    require_shape('scales', feedback.scales, (len(rows), 1, 1))
    if np.any(feedback.scales <= 0):
        raise ManagerError('invalid_input', 'Nonpositive input scales')
    # 标签里的 NaN 留给审计去筛；这里绝不悄悄截短配对
    require_shape('target', references.target, (len(rows), CHANNELS, NT, NC), finite=False)
    return PairCheck(True, len(rows), feedback.encoder_hash, feedback.transform_id)


def compute_residuals(input_batch, references):
    """每个用户的相对残差 ||标签 - 输入||² / ||输入||²（输入能量为 0 时报错）。"""
    rows = as_row_ids(input_batch.rows)
    if input_batch.batch_id != references.input_id or not np.array_equal(
        rows, as_row_ids(references.rows)
    ):
        raise ManagerError('split_mismatch', 'Input/reference order or binding mismatch')
    if input_batch.transform_id != TRANSFORM_ID:
        raise ManagerError('incompatible_model', 'Unsupported input transform')
    require_shape('input', input_batch.x, (len(rows), CHANNELS, NT, NC), finite=False)
    require_shape('reference', references.target, (len(rows), CHANNELS, NT, NC), finite=False)
    x = np.asarray(input_batch.x, dtype=np.float64)
    y = np.asarray(references.target, dtype=np.float64)
    power = np.sum(x * x, axis=(1, 2, 3))
    if np.any(power == 0):
        raise ManagerError('invalid_input', 'Zero-energy measured input')
    # 相对 eps：物理功率再小也不会被 eps 淹没
    with np.errstate(invalid='ignore', divide='ignore', over='ignore'):
        return np.sum((y - x) ** 2, axis=(1, 2, 3)) / (power * (1.0 + np.finfo(np.float64).eps))


def _threshold(thresholds, name):
    """读取非负有限的阈值。"""
    value = float(get_threshold(thresholds, name))
    if not np.isfinite(value) or value < 0:
        raise ManagerError('invalid_input', 'Invalid threshold: ' + name)
    return value


def audit_training_batch(input_batch, train_refs, audit_input, audit_refs, thresholds):
    """审计一批训练参考，返回 AuditReport。

    - 单样本：残差非有限或超过 audit_residual_threshold 的样本判为无效。
    - 批级冲突：训练批与独立审计批的残差中位数相差超过 audit_conflict_threshold，
      或审计批本身异常、证据过期（超过 max_evidence_age 个窗口），都视为冲突。
    - 权重：有效样本按 min(1, residual_clip / 残差) 加权后归一化。
    - 冲突时所有训练用户都列入待复测名单，否则只列无效样本；名单按严重度降序。
    """
    if train_refs.purpose != 'train' or audit_refs.purpose != 'audit':
        raise ManagerError('split_mismatch', 'Expected separate train and audit references')
    if set(input_batch.rows).intersection(audit_input.rows):
        raise ManagerError('split_mismatch', 'Independent audit users overlap training users')
    residuals = compute_residuals(input_batch, train_refs)
    audit_residuals = compute_residuals(audit_input, audit_refs)
    ceiling = _threshold(thresholds, 'audit_residual_threshold')
    clip = _threshold(thresholds, 'residual_clip')
    conflict_threshold = _threshold(thresholds, 'audit_conflict_threshold')
    minimum = int(get_threshold(thresholds, 'min_train_users'))
    if minimum < 1:
        raise ManagerError('invalid_input', 'min_train_users must be positive')
    now = int(
        thresholds.get(
            'current_window',
            max(
                input_batch.collected_window,
                train_refs.collected_window,
                audit_input.collected_window,
                audit_refs.collected_window,
            ),
        )
    )
    max_age = int(get_threshold(thresholds, 'max_evidence_age'))
    stale = any(
        now - batch.collected_window > max_age or batch.collected_window > now
        for batch in (input_batch, train_refs, audit_input, audit_refs)
    )
    valid = np.isfinite(residuals) & (residuals <= ceiling)
    if stale:
        valid[:] = False
    reasons = tuple(
        (
            'stale_evidence'
            if stale
            else 'nonfinite'
            if not np.isfinite(r)
            else 'high_residual'
            if r > ceiling
            else ''
        )
        for r in residuals
    )
    audit_finite = audit_residuals[np.isfinite(audit_residuals)]
    train_finite = residuals[np.isfinite(residuals)]
    # 比较的是两批不同用户的残差分布，而不是逐元素相减。
    # 来源声明不保证独立；复测可以合法地使用与审计相同的来源。
    conflict = bool(
        stale
        or not len(audit_finite)
        or len(audit_finite) != len(audit_residuals)
        or not len(train_finite)
    )
    if len(audit_finite) and len(train_finite):
        conflict |= bool(
            abs(float(np.median(train_finite)) - float(np.median(audit_finite)))
            > conflict_threshold
            or float(np.median(audit_finite)) > ceiling
        )
    weights = np.zeros(len(residuals), dtype=np.float32)
    weights[valid] = np.minimum(1.0, clip / np.maximum(residuals[valid], np.finfo(np.float64).eps))
    if weights.sum() > 0:
        weights /= weights.sum(dtype=np.float64)
    # 报告里直接存按严重度排好序的待复测用户，
    # 这样 select_repair_rows 只是"测量前"的纯选择，不需要再看数据。
    suspicious = np.flatnonzero(~valid) if not conflict else np.arange(len(residuals))
    severity = np.where(np.isfinite(residuals), residuals, np.inf)
    order = sorted(suspicious, key=lambda i: (-severity[i], int(input_batch.rows[i])))
    repair_rows = np.asarray([input_batch.rows[i] for i in order], dtype=np.int64)
    return AuditReport(
        valid,
        residuals.astype(np.float64),
        weights,
        reasons,
        conflict,
        repair_rows,
        bool(valid.sum() >= minimum and not conflict and weights.sum() > 0),
    )


def select_repair_rows(report, limit=DEFAULT_REPAIR_USERS):
    """在看到复测结果之前，从待复测名单中取前 limit 个用户。"""
    if type(limit) is not int or limit < 0:
        raise ManagerError('invalid_input', 'Repair limit must be nonnegative integer')
    return np.asarray(report.need_repair_rows[:limit], dtype=np.int64).copy()


def replace_references(train_refs, repair_refs):
    """用复测标签替换对应训练用户的标签，用户集合不变。

    复测批必须绑定原训练输入（ID 相同，或为 "<原输入ID>:<后缀>" 形式的子批次）。
    """
    if train_refs.purpose != 'train' or repair_refs.purpose != 'repair':
        raise ManagerError('split_mismatch', 'Only repair references may replace training labels')
    original, repair = as_row_ids(train_refs.rows), as_row_ids(repair_refs.rows)
    if not set(repair).issubset(original):
        raise ManagerError('split_mismatch', 'Repair introduced a new user')
    if repair_refs.input_id != train_refs.input_id:
        # 子批次可以有自己的 ID，但必须以 "<父输入ID>:" 开头；无关批次一律拒绝
        if not repair_refs.input_id.startswith(train_refs.input_id + ':'):
            raise ManagerError('split_mismatch', 'Repair is not bound to the original input')
    if repair_refs.collected_window < train_refs.collected_window:
        raise ManagerError('stale_evidence', 'Repair predates original labels')
    require_shape('repair target', repair_refs.target, (len(repair), CHANNELS, NT, NC))
    require_shape(
        'train target', train_refs.target, (len(original), CHANNELS, NT, NC), finite=False
    )
    target = train_refs.target.copy()
    lookup = {int(row): i for i, row in enumerate(original)}
    for j, row in enumerate(repair):
        target[lookup[int(row)]] = repair_refs.target[j]
    # 合并后保留两份来源 ID；混合来源明确写成 "A+B"，不冒称单一独立来源
    source = (
        repair_refs.source
        if len(repair) == len(original)
        else f'{train_refs.source}+{repair_refs.source}'
    )
    return ReferenceBatch(
        train_refs.reference_id + '|' + repair_refs.reference_id,
        original.copy(),
        target,
        source,
        'train',
        train_refs.input_id,
        min(train_refs.collected_window, repair_refs.collected_window),
    )


def make_training_batch(feedback, references, audit, mode):
    """按审计结果组装训练批。

    mode=screened_mse：有效样本等权；mode=residual_weighted：使用审计给出的残差权重。
    无效样本权重为 0、标签置 0（防止 0×NaN）；审计不足或冲突时拒绝。
    """
    validate_pairs(feedback, references)
    if references.purpose != 'train':
        raise ManagerError(
            'split_mismatch', 'Audit/validation/service references cannot enter gradients'
        )
    if mode not in ('screened_mse', 'residual_weighted'):
        raise ManagerError('invalid_input', 'Unknown fixed training mode')
    n = len(feedback.rows)
    require_shape('valid_mask', audit.valid_mask, (n,))
    require_shape('audit weights', audit.weights, (n,))
    if not audit.sufficient or audit.conflict:
        raise ManagerError('insufficient_users', 'Audit is not sufficient for training')
    valid = np.asarray(audit.valid_mask, dtype=bool)
    weights = (
        valid.astype(np.float64)
        if mode == 'screened_mse'
        else np.where(valid, audit.weights, 0.0).astype(np.float64)
    )
    if np.any(weights < 0) or not np.isfinite(weights).all() or weights.sum() <= 0:
        raise ManagerError('invalid_input', 'No positive finite training weight')
    if not np.isfinite(references.target[valid]).all():
        raise ManagerError('nonfinite', 'Valid training targets must be finite')
    weights /= weights.sum()
    target = references.target.copy()
    # 无效样本权重为 0；把标签置 0 是为了避免 0×NaN 污染损失
    target[~valid] = 0
    return TrainingBatch(
        feedback.codes.copy(),
        target,
        weights.astype(np.float32),
        feedback.rows.copy(),
        feedback.encoder_hash,
        feedback.transform_id,
        tuple(references.reference_id.split('|')),
    )
