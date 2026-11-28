"""运行监测：同一输入的"编码→解码"一致性，作为不看真值的廉价代理信号。

它和输入共享测量误差，所以只能提示异常，不能当作真实 CSI 误差；共同偏差可能完全骗过它。
"""

import time
from dataclasses import dataclass

import numpy as np

from ..core.thresholds import FALLBACKS, get_threshold
from ..core.types import ManagerError
from ..env.transforms import to_network


@dataclass(frozen=True)
class AlarmState:
    """连续异常计数器；模型版本变化或窗口不连续时清零。"""

    model_id: str = ''
    last_window: int = -1
    consecutive_bad: int = 0
    triggered: bool = False
    missing_count: int = 0

    @property
    def alarm(self):
        """是否已确认告警（连续两个服务窗口异常）。"""
        return self.triggered


def monitor_window(model, input_batch, feedback, thresholds):
    """对一个服务窗口计算重建残差摘要（中位数、95 分位、异常比例、缺测/非有限数）。

    残差 = ||重建 - 输入||² / ||输入||²，在网络坐标下计算；值越大越差。
    推理失败不会抛出，而是在报告中标记 inference_failed，由上层决定是否紧急保护。
    """
    start = time.monotonic()
    model_id = str(getattr(model, 'model_id', getattr(model, 'id', '')))
    report = dict(
        model_id=model_id,
        window=input_batch.collected_window,
        median=None,
        p95=None,
        anomaly_fraction=None,
        missing_count=0,
        nonfinite_count=0,
        bad=False,
        inference_failed=False,
        seconds=0.0,
        proxy='same_input_consistency',
    )
    try:
        if feedback.input_id != input_batch.batch_id or not np.array_equal(
            feedback.rows, input_batch.rows
        ):
            raise ManagerError('split_mismatch', 'Monitoring feedback is bound to another input')
        if feedback.transform_id != input_batch.transform_id:
            raise ManagerError('incompatible_model', 'Monitoring representation mismatch')
        # 测试用的鸭子类型模型不需要 torch；正式解码在用到时才导入，
        # 这样本模块在只有 NumPy 的环境里也能导入。
        if hasattr(model, 'decode_feedback'):
            physical = model.decode_feedback(feedback)
        else:
            from .model_io import decode_feedback, hash_module

            physical = decode_feedback(model, feedback)
            report['model_id'] = hash_module(model.decoder)
        pred = to_network(physical, input_batch.scales)
        x = np.asarray(input_batch.x, dtype=np.float64)
        if pred.shape != x.shape:
            raise ManagerError('invalid_input', 'Monitoring reconstruction shape mismatch')
        finite = np.isfinite(x).all(axis=(1, 2, 3)) & np.isfinite(pred).all(axis=(1, 2, 3))
        energy = np.sum(x * x, axis=(1, 2, 3))
        valid = finite & (energy > 0)
        report['nonfinite_count'] = int((~finite).sum())
        report['missing_count'] = int((finite & (energy <= 0)).sum())
        if valid.any():
            residual = (
                np.sum((pred[valid].astype(np.float64) - x[valid]) ** 2, axis=(1, 2, 3))
                / energy[valid]
            )
            report['median'] = float(np.median(residual))
            report['p95'] = float(np.quantile(residual, 0.95))
            report['anomaly_fraction'] = float(
                np.mean(residual > get_threshold(thresholds, 'monitor_residual_threshold'))
            )
            report['bad'] = bool(
                report['median'] > get_threshold(thresholds, 'monitor_threshold')
                or report['anomaly_fraction']
                > get_threshold(thresholds, 'monitor_anomaly_fraction')
            )
        elif not len(x):
            report['missing_count'] = 1
    except (ManagerError, RuntimeError, ValueError, TypeError, FloatingPointError) as exc:
        report['inference_failed'] = True
        report['missing_count'] = len(input_batch.rows)
        report['error_code'] = getattr(exc, 'code', 'invalid_input')
        if report['error_code'] == 'nonfinite':
            report['nonfinite_count'] = len(input_batch.rows)
    report['seconds'] = time.monotonic() - start
    return report


def update_alarm(previous, report):
    """根据新窗口的报告更新告警状态；重复窗口不产生新证据，缺测窗口清零计数。"""
    previous = previous or AlarmState()
    model_id = str(report.get('model_id', ''))
    window = int(report['window'])
    if model_id == previous.model_id and window <= previous.last_window:
        return previous  # a duplicated/replayed window cannot create evidence
    count = (
        previous.consecutive_bad
        if model_id == previous.model_id and window == previous.last_window + 1
        else 0
    )
    missing = int(report.get('missing_count', 0)) + int(report.get('nonfinite_count', 0))
    if missing or report.get('inference_failed'):
        count = 0
    elif report.get('bad', False):
        count += 1
    else:
        count = 0
    return AlarmState(model_id, window, count, count >= 2, previous.missing_count + missing)


def should_emergency_hold(report, cfg):
    """推理失败、出现非有限值或缺测超限时返回 True（触发公共保护，而不是由准确效用触发）。"""

    def get(name, default):
        return cfg.get(name, default) if isinstance(cfg, dict) else getattr(cfg, name, default)

    return bool(
        report.get('inference_failed')
        or report.get('nonfinite_count', 0) > 0
        or report.get('missing_count', 0) > get('max_missing_users', FALLBACKS['max_missing_users'])
        or report.get('invalid_code', False)
    )
