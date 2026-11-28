"""通用输入检查；检查失败一律抛 ManagerError，绝不截断或补零后继续。"""

import numpy as np

from .types import ManagerError


def require_shape(name, array, shape, finite=True):
    """检查数组维度（None 表示该维任意）；finite=True 时还要求全部有限。

    形状不符抛 invalid_input，含 NaN/Inf 抛 nonfinite。
    """
    a = np.asarray(array)
    if a.ndim != len(shape) or any(s is not None and n != s for n, s in zip(a.shape, shape)):
        raise ManagerError('invalid_input', f'{name}: expected {shape}, got {a.shape}')
    if finite and not np.isfinite(a).all():
        raise ManagerError('nonfinite', name)


def as_row_ids(value, name='rows'):
    """把 RowSet 或数组规整为 int64 用户行号副本；要求一维、非负、不重复。"""
    value = value.rows if hasattr(value, 'rows') else value
    rows = np.asarray(value)
    if (
        rows.ndim != 1
        or rows.dtype.kind not in 'iu'
        or np.any(rows < 0)
        or len(np.unique(rows)) != len(rows)
    ):
        raise ManagerError('invalid_input', f'{name} must be unique nonnegative integer IDs')
    return rows.astype(np.int64, copy=True)


def positive_int(value, name):
    """要求严格的正整数（bool 不算整数），返回原值。"""
    if type(value) is not int or value <= 0:
        raise ManagerError('invalid_input', name + ' must be a positive integer')
    return value
