"""离线经验校准：确定规则阈值，并检查有噪验证在小样本下的表现。

只有这里的采集函数可以读准确 H（用于计算真实效用对比）；原始真值只进私有产物，
不会写进在线使用的冻结阈值。重复噪声试验不增加独立用户或地块数，结论也不是统计安全保证。
"""

from pathlib import Path

import numpy as np

from ..core.checks import require_shape
from ..core.constants import NC, NT
from ..core.records import file_hash, save_summary
from ..core.thresholds import DEFAULTS, adequacy, get_threshold, parse_noise_range
from ..core.types import ManagerError


def collect_calibration_observations(
    base, simulator, dev_plan, *, parcel_id, seed, tones=8, symbols=8, mode='development'
):
    """采集校准样本：开发审计用户的监测残差、标签残差，以及固定波束对比的 20 次重复探测。

    对比波束为"基础模型波束 vs 只用第一根天线"，在看数据之前就固定；
    真实效用对比只在离线计算并写入私有样本。模拟器的在线探测接口不允许审计用户，
    所以这里直接调用测量函数，而不放宽在线接口。
    """
    from ..env.measurement import beam_from_csi, derive_seed, estimate_probe_quality, simulate_probe
    from ..env.transforms import to_network
    from ..tools.model_io import decode_feedback, encode_feedback

    if mode == 'final':
        raise ManagerError('split_mismatch', 'Cannot calibrate on a final-mode plan')
    rows = dev_plan.audit
    measured = simulator.input_for(rows, 'calibration-input')
    refs = simulator.reference_for(measured.batch_id, 'B', 'audit', 'calibration-reference')
    reconstructed = decode_feedback(base, encode_feedback(base, measured))
    pred = to_network(reconstructed, measured.scales)
    energy = np.sum(measured.x.astype(np.float64) ** 2, axis=(1, 2, 3))
    if np.any(energy <= 0) or not np.isfinite(energy).all():
        raise ManagerError('invalid_input', 'Calibration input has zero/nonfinite energy')
    monitor = np.sum((pred.astype(np.float64) - measured.x) ** 2, axis=(1, 2, 3)) / energy
    residual = np.sum((refs.target.astype(np.float64) - measured.x) ** 2, axis=(1, 2, 3)) / energy
    # 显式的离线特权访问：准确 H 不会传给任何在线工具
    h = simulator.offline_physical(rows)
    require_shape('calibration physical channels', h, (len(rows), NT, NC))
    noise = simulator.probe_noise_power
    if not np.isfinite(noise) or noise <= 0:
        raise ManagerError('invalid_input', 'Positive probe noise is required for calibration')
    tone_count = tones
    if (
        type(tone_count) is not int
        or not 1 <= tone_count <= NC
        or type(symbols) is not int
        or symbols < 1
    ):
        raise ManagerError('invalid_input', 'Invalid calibration probe dimensions')
    tones = np.linspace(0, NC - 1, tone_count, dtype=np.int64)
    old_beam = beam_from_csi(reconstructed)
    alternative = np.zeros_like(old_beam)
    alternative[:, 0, :] = 1
    beams = np.stack([old_beam, alternative], axis=1)
    signal = np.sum(h.astype(np.complex128)[:, None] * beams, axis=2)[:, :, tones]
    true_quality = np.mean(np.log2(1 + np.abs(signal) ** 2 / noise), axis=-1)
    parcel = str(parcel_id)
    records = []
    replicates = 20  # 固定的小规模初始研究，永远不足以满足 final 模式
    for replicate in range(replicates):
        key = derive_seed(seed, parcel, 0, 'offline-calibration', 'paired-beam', replicate)
        received = simulate_probe(h, beams, tones, symbols, noise, key)
        quality = estimate_probe_quality(received, noise)
        records.append(
            dict(
                parcel_id=parcel,
                replicate=replicate,
                rows=rows.rows.tolist(),
                noise_power=noise,
                quality=quality.tolist(),
                true_quality=true_quality.tolist(),
            )
        )
    return {
        'monitor': monitor.tolist(),
        'residual': residual.tolist(),
        'rows': rows.rows.tolist(),
        'parcel_id': parcel,
        'references': len(rows),
        'probe_calibration': {
            'schema': 1,
            'mode': 'empirical',
            'records': records,
            'replicates': replicates,
            'probe_records': 2 * len(rows) * replicates,
            'alternative': 'fixed_first_antenna',
            'tones': tones.tolist(),
            'symbols': symbols,
            'sampling': 'fixed audit users; repeated independent measurement noise',
            'truth_access': 'offline_private_only',
        },
    }


def fit_thresholds(samples, grid=None):
    """用开发用户残差的分位数设定监测阈值、残差裁剪和审计阈值；其余沿用默认值。"""
    monitor = np.asarray(samples['monitor'])
    residual = np.asarray(samples['residual'])
    if (
        monitor.ndim != 1
        or residual.shape != monitor.shape
        or len(monitor) < 8
        or not np.isfinite(monitor).all()
        or not np.isfinite(residual).all()
    ):
        raise ManagerError(
            'invalid_input', 'Calibration requires >=8 aligned finite development users'
        )
    result = DEFAULTS.copy()
    result.update(
        monitor_threshold=float(np.quantile(monitor, 0.95)),
        monitor_residual_threshold=float(np.quantile(monitor, 0.95)),
        residual_clip=max(float(np.quantile(residual, 0.95)), 1e-8),
        audit_residual_threshold=max(float(np.quantile(residual, 0.99)), 1e-8),
    )
    return result


def _interval_decision(low, high, cutoff):
    """区间相对某个分界的判定：整体在上方为 pass，整体在下方为 fail，否则 unknown。"""
    if low is None or high is None:
        return 'unknown'
    if low >= cutoff:
        return 'pass'
    if high < cutoff:
        return 'fail'
    return 'unknown'


def check_probe_calibration(samples, thresholds):
    """按"每组用户数"统计有噪验证的经验表现：区间覆盖率、unknown 率、误判率、失败率。

    unknown 区间计为未覆盖；误判指 target 增益或 retained 损失的判定与离线真值相反。
    这些都是单域、固定波束对比的诊断，不是整轮或两域联合的保证。
    """
    from ..env.measurement import derive_seed
    from ..tools.validation import bootstrap_interval, paired_effect

    study = samples.get('probe_calibration') or {}
    if study.get('schema', 1) != 1:
        raise ManagerError('invalid_input', 'Unsupported calibration study schema')
    records = study.get('records', [])
    repeats = get_threshold(thresholds, 'bootstrap_repeats')
    minimum = get_threshold(thresholds, 'min_validation_users')
    level = get_threshold(thresholds, 'bootstrap_level')
    if type(repeats) is not int or repeats < 1 or type(minimum) is not int or minimum < 1:
        raise ManagerError('invalid_input', 'Invalid calibration sample/replicate configuration')
    if not np.isfinite(level) or not 0 < level < 1:
        raise ManagerError('invalid_input', 'Invalid calibration confidence level')
    gain = get_threshold(thresholds, 'target_gain')
    loss = get_threshold(thresholds, 'retained_loss')
    if not np.isfinite([gain, loss]).all() or min(gain, loss) < 0:
        raise ManagerError('invalid_input', 'Invalid calibration decision cutoffs')
    groups, parcels, identities, noise_values = {}, {}, set(), []
    parcel_rows, row_parcels = {}, {}
    for record in records:
        parcel, replicate = str(record['parcel_id']), record['replicate']
        if type(replicate) is not int or replicate < 0 or (parcel, replicate) in identities:
            raise ManagerError('invalid_input', 'Duplicate or invalid calibration trial')
        identities.add((parcel, replicate))
        rows = np.asarray(record['rows'])
        if (
            rows.ndim != 1
            or rows.dtype.kind not in 'iu'
            or len(rows) == 0
            or len(np.unique(rows)) != len(rows)
            or np.any(rows < 0)
        ):
            raise ManagerError('invalid_input', 'Invalid calibration user identities')
        ordered = tuple(sorted(rows.tolist()))
        if parcel in parcel_rows and parcel_rows[parcel] != ordered:
            raise ManagerError(
                'split_mismatch', 'Repeat-noise trial changed its fixed audit population'
            )
        parcel_rows[parcel] = ordered
        for row in ordered:
            if row in row_parcels and row_parcels[row] != parcel:
                raise ManagerError('split_mismatch', 'A user was counted under different parcels')
            row_parcels[row] = parcel
        n = len(rows)
        truth = np.asarray(record['true_quality'], dtype=np.float64)
        require_shape('offline true quality', truth, (n, 2))
        if np.any(truth < 0):
            raise ManagerError('invalid_input', 'Negative true quality')
        quality = np.asarray(record['quality'], dtype=np.float64)
        require_shape('calibration measured quality', quality, (n, 2), finite=False)
        failed = not np.isfinite(quality).all() or np.any(quality < 0)
        noise = float(record['noise_power'])
        if not np.isfinite(noise) or noise <= 0:
            raise ManagerError('invalid_input', 'Invalid calibration noise power')
        noise_values.append(noise)
        parcels[parcel] = parcels.get(parcel, 0) + 1
        counts = sorted({min(4, n), min(8, n), n})
        # 子集由稳定的用户 ID 决定，与接收顺序无关
        order = np.argsort(rows)
        permutation = np.random.default_rng(
            derive_seed(17, parcel, 0, 'calibration-subset', '', 'fixed')
        ).permutation(n)
        for count in counts:
            index = order[permutation[:count]]
            group = groups.setdefault(
                str(count),
                dict(
                    users=count,
                    trials=0,
                    intervals=0,
                    covered=0,
                    unknown=0,
                    failures=0,
                    false_decisions=0,
                    true_gain_trials=0,
                    true_harm_trials=0,
                    absolute_bias_sum=0.0,
                    estimates=0,
                ),
            )
            group['trials'] += 1
            actual = paired_effect(truth[index]).mean
            if actual is not None:
                group['true_gain_trials'] += int(actual >= gain)
                group['true_harm_trials'] += int(actual < -loss)
            if failed:
                group['failures'] += 1
                group['unknown'] += 1
                continue
            seed = derive_seed(17, parcel, count, 'calibration-bootstrap', '', replicate)
            estimate = paired_effect(quality[index]).mean
            low, high = bootstrap_interval(quality[index], seed, repeats, level, minimum)
            if estimate is not None and actual is not None:
                group['absolute_bias_sum'] += abs(estimate - actual)
                group['estimates'] += 1
            if low is not None and actual is not None:
                group['intervals'] += 1
                group['covered'] += int(low <= actual <= high)
            decisions = [_interval_decision(low, high, cutoff) for cutoff in (gain, -loss)]
            if actual is None or 'unknown' in decisions:
                group['unknown'] += 1
            if actual is not None:
                wrong = any(
                    (decision == 'pass' and actual < cutoff)
                    or (decision == 'fail' and actual >= cutoff)
                    for decision, cutoff in zip(decisions, (gain, -loss))
                )
                group['false_decisions'] += int(wrong)
    for group in groups.values():
        trials = group['trials']
        group.update(
            coverage_rate=group['covered'] / trials,
            conditional_coverage=group['covered'] / group['intervals']
            if group['intervals']
            else None,
            unknown_rate=group['unknown'] / trials,
            failure_rate=group['failures'] / trials,
            false_decision_rate=group['false_decisions'] / trials,
            mean_absolute_effect_error=group['absolute_bias_sum'] / group['estimates']
            if group['estimates']
            else None,
        )
        del group['absolute_bias_sum']
    report = dict(
        schema=1,
        mode='empirical',
        statistical_guarantee=False,
        independent_parcels=len(parcels),
        independent_users=len(row_parcels),
        replicates_by_parcel=parcels,
        bootstrap_repeats=repeats,
        confidence_level=level,
        min_validation_users=minimum,
        by_user_count=groups,
        calibrated_noise_range=[min(noise_values), max(noise_values)] if noise_values else None,
        scope='single-domain fixed-beam contrast, fixed-user repeated-noise diagnostics',
        limitations=[
            'Repeated noise trials do not add independent users or parcels.',
            'User-bootstrap coverage is empirical, not a statistical safety guarantee.',
            'One fixed beam contrast does not represent all learned candidates '
            'or adaptive episodes.',
        ],
    )
    report['adequacy'] = adequacy(report)
    report['status'] = 'validated' if report['adequacy']['met'] else 'not_validated'
    report['reason'] = (
        'Predeclared empirical screening criteria met; no formal guarantee.'
        if report['adequacy']['met']
        else 'Insufficient or unsuccessful empirical calibration study.'
    )
    return report


def save_thresholds(thresholds, provenance, path):
    """写冻结阈值文件（不覆盖）；拒绝把原始真值记录写进去，返回文件哈希。"""
    path = Path(path)
    if path.exists():
        raise FileExistsError(path)
    report = provenance.get('probe_calibration', {'status': 'not_validated'})
    # 只允许汇总诊断进入在线阈值文件；误带原始真值则拒绝
    if 'records' in report or 'true_quality' in report:
        raise ManagerError('invalid_input', 'Raw offline calibration truth cannot be frozen online')
    frozen = dict(thresholds)
    noise_range = parse_noise_range(report.get('calibrated_noise_range'))
    if noise_range is not None:
        frozen['calibrated_noise_range'] = noise_range
    frozen['calibration_mode'] = 'empirical'
    save_summary(
        path, {'thresholds': frozen, 'provenance': provenance, 'probe_calibration': report}
    )
    return file_hash(path)


def run_calibration(cfg):
    """calibrate 命令：在 smoke 限额下建一回合，收集校准样本并写出冻结阈值文件。

    全部结果写在 exps/<exp_name>/：冻结阈值 thresholds.json、配置快照、用户分配，
    以及只含原始准确参考的 private/calibration_samples.json（不进入阈值文件）。
    需要已登记的基础模型，但不需要（也不读取）已有阈值文件。之后的运行用
    paths.calibration_exp = <exp_name> 引用这里的阈值。
    """
    from ..core.config import with_changes
    from ..engine.runner import build_episode

    cal_cfg = with_changes(
        cfg,
        mode='smoke',
        candidate_limit=1,
        update_steps=2,
        train_users=min(cfg.budget.train_users, 16),
        min_train_users=min(cfg.budget.min_train_users, 16),
        thresholds_file='',
        calibration_exp='',
    )
    context = build_episode(cal_cfg)
    try:
        samples = collect_calibration_observations(
            context.runtime.models['base'],
            context.simulator,
            context.runtime.plan,
            parcel_id=cal_cfg.run.parcel_id,
            seed=cal_cfg.run.seed,
            tones=cal_cfg.probe.tones,
            symbols=cal_cfg.probe.symbols,
            mode=cal_cfg.run.mode,
        )
        thresholds = fit_thresholds(samples)
        probe = check_probe_calibration(samples, thresholds)
        save_summary(context.output / 'private/calibration_samples.json', samples)
    finally:
        context.store.close()
    digest = save_thresholds(
        thresholds,
        {
            'transform_id': cfg.transform_id,
            'parcel_ids': [cfg.run.parcel_id],
            'model_checkpoint_sha256': file_hash(cfg.paths.base_checkpoint),
            'probe_calibration': probe,
            'references': samples['references'],
        },
        context.output / 'thresholds.json',
    )
    output = str(context.output / 'thresholds.json')
    return {'thresholds_file': output, 'sha256': digest, 'probe_calibration': probe}
