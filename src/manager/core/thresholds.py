"""阈值默认值、冻结阈值文件的加载，以及校准是否"充分"的判定规则。

- DEFAULTS：校准会写入 thresholds.json 的阈值及其默认值。
- FALLBACKS：在 DEFAULTS 之外再补上协议参数（有效期、置信水平等），工具一律通过
  get_threshold() 取值，保证默认值只在这一处定义。
- ADEQUACY_CRITERIA / adequacy()：final 模式要求的经验校准充分性条件。
"""

import json
from pathlib import Path

import numpy as np

from .constants import TRANSFORM_ID
from .types import ManagerError

# 校准产物中的阈值及默认值（含义见 docs/设计草案/地块实验/06 篇第 10-13 节）
DEFAULTS = dict(
    monitor_threshold=1.0,
    monitor_residual_threshold=1.0,
    monitor_anomaly_fraction=0.5,
    residual_clip=1.0,
    audit_residual_threshold=4.0,
    audit_conflict_threshold=2.0,
    min_train_users=16,
    min_validation_users=8,
    target_gain=0.02,
    retained_loss=0.02,
    rollback_threshold=0.05,
    bootstrap_repeats=1000,
    max_evidence_age=2,
)

# 协议参数的默认值（校准不产生、也不写入 thresholds.json）；工具一律经 get_threshold() 读取。
FALLBACKS = dict(
    DEFAULTS,
    monitor_anomaly_fraction=0.5,
    validation_ttl=2,
    bootstrap_level=0.95,
    eps=1e-12,
    max_missing_users=0,
)


def get_threshold(thresholds, name):
    """取阈值；阈值字典里没有时用 FALLBACKS 中的默认值。"""
    return thresholds.get(name, FALLBACKS[name])


# 工程筛查条件：在看校准结果之前就固定。满足它只是"经验上可用"，不是形式化的覆盖率/安全保证。
ADEQUACY_CRITERIA = dict(
    min_parcels=3,
    min_replicates_per_parcel=100,
    min_users=8,
    min_bootstrap_repeats=1000,
    min_coverage=0.90,
    max_unknown_rate=0.50,
    max_false_decision_rate=0.05,
)


def adequacy(report):
    """根据校准报告的汇总数据重新判定充分性（不信任手改的 status 字段）。"""
    criteria = ADEQUACY_CRITERIA
    groups = report.get('by_user_count', {})
    eligible = [g for g in groups.values() if g.get('users', 0) >= criteria['min_users']]
    checks = {
        'multiple_development_parcels': report.get('independent_parcels', 0)
        >= criteria['min_parcels'],
        'repeat_noise_trials': bool(report.get('replicates_by_parcel'))
        and all(
            count >= criteria['min_replicates_per_parcel']
            for count in report.get('replicates_by_parcel', {}).values()
        ),
        'bootstrap_resolution': report.get('bootstrap_repeats', 0)
        >= criteria['min_bootstrap_repeats'],
        'sufficient_user_groups': bool(eligible),
        'coverage': bool(eligible)
        and all(
            g.get('coverage_rate') is not None and g['coverage_rate'] >= criteria['min_coverage']
            for g in eligible
        ),
        'unknown_rate': bool(eligible)
        and all(g.get('unknown_rate', 1.0) <= criteria['max_unknown_rate'] for g in eligible),
        'false_decision_rate': bool(eligible)
        and all(
            g.get('false_decision_rate', 1.0) <= criteria['max_false_decision_rate']
            for g in eligible
        ),
        'no_measurement_failures': bool(eligible)
        and all(g.get('failure_rate', 1.0) == 0 for g in eligible),
        # 只有极端好或极端坏的试验，无法校准"是否放行"的边界
        'both_effect_regimes': bool(eligible)
        and all(
            g.get('true_gain_trials', 0) > 0 and g.get('true_harm_trials', 0) > 0 for g in eligible
        ),
    }
    return {'criteria': dict(criteria), 'checks': checks, 'met': all(checks.values())}


def parse_noise_range(value):
    """解析 [最小, 最大] 噪声功率范围；None 原样返回，格式不对抛 invalid_input。"""
    if value is None:
        return None
    array = np.asarray(value, dtype=np.float64)
    if array.shape != (2,) or not np.isfinite(array).all() or array[0] <= 0 or array[1] < array[0]:
        raise ManagerError('invalid_input', 'Invalid calibrated noise range')
    return array.tolist()


def load_frozen_thresholds(path, model_spec, mode):
    """读取冻结阈值并核对它与当前模型、预处理是否匹配。

    - 无阈值文件：仅 smoke 允许，返回合成默认值并标记 synthetic_defaults。
    - final 模式：还要求校准报告 status=validated 且重新计算的充分性条件全部满足。
    返回的字典额外带 calibration_status 和 statistical_guarantee=False。
    """
    if not path:
        if mode != 'smoke':
            raise ManagerError('invalid_input', 'Frozen thresholds required outside smoke')
        return {
            **DEFAULTS,
            'min_train_users': 2,
            'min_validation_users': 2,
            'calibration_status': 'synthetic_defaults',
            'statistical_guarantee': False,
        }
    obj = json.loads(Path(path).read_text(encoding='utf-8'))
    prov = obj['provenance']
    metadata = model_spec.get('metadata', {})
    if prov.get('transform_id') != TRANSFORM_ID:
        raise ManagerError('incompatible_model', 'Threshold transform mismatch')
    if not prov.get('model_checkpoint_sha256') or prov.get(
        'model_checkpoint_sha256'
    ) != metadata.get('checkpoint_sha256'):
        raise ManagerError('incompatible_model', 'Threshold model mismatch')
    thresholds = {**DEFAULTS, **obj['thresholds']}
    if not all(np.isfinite(v) for v in thresholds.values() if isinstance(v, (int, float))):
        raise ManagerError('invalid_input', 'Nonfinite threshold')
    report = obj.get('probe_calibration', {})
    noise_range = parse_noise_range(thresholds.get('calibrated_noise_range'))
    if noise_range != parse_noise_range(report.get('calibrated_noise_range')):
        raise ManagerError(
            'incompatible_model', 'Frozen noise range differs from calibration report'
        )
    if mode == 'final':
        if (
            report.get('status') != 'validated'
            or report.get('mode') != 'empirical'
            or noise_range is None
            or not adequacy(report)['met']
            or report.get('adequacy', {}).get('met') is not True
        ):
            raise ManagerError(
                'invalid_input',
                'Final mode requires empirical adequacy criteria and validated status',
            )
    return {
        **thresholds,
        'calibration_status': 'empirical_development',
        'statistical_guarantee': False,
    }
