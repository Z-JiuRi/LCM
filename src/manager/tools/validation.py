"""有噪功能验证：在两个域上对新旧模型做用户配对的导频探测，估计相对效用变化。

- target 域：当前地块，检验更新是否带来改善；retained 域：保留检查地块，检验是否遗忘。
- 区间来自按用户配对的 bootstrap，是经验区间，不是统计安全保证。
- 不接受准确 H、事件脚本或离线评分作为输入。
"""

import hashlib
import json

import numpy as np

from ..core.checks import as_row_ids, positive_int, require_shape
from ..core.constants import DOMAINS
from ..core.thresholds import get_threshold
from ..core.types import EffectEstimate, ManagerError, ProbeRequest, ValidationReport


def make_probe_request(candidate_ref, active_ref, rows_by_domain, cfg, opportunity):
    """在测量之前锁定两个域的探测计划（模型对、用户、频点、符号数）。

    cfg 为普通字典：excluded_rows 是账本给出的已用于 train/audit/验证的用户；
    purpose 为 validate（默认）或 post（上线后检查，使用服务片的预分配用户）。
    """
    from .model_io import verify_compatible

    verify_compatible(candidate_ref, active_ref, active_ref.encoder_hash)
    if not isinstance(rows_by_domain, dict) or set(rows_by_domain) != set(DOMAINS):
        raise ManagerError('invalid_input', 'Need target and retained rows')
    purpose = cfg.get('purpose', 'validate')
    if purpose not in ('validate', 'post'):
        raise ManagerError('invalid_input', 'Unknown probe purpose')
    count = positive_int(
        cfg.get('post_users', cfg.get('validation_users', 8))
        if purpose == 'post'
        else cfg.get('validation_users', 8),
        'probe users',
    )
    nc = active_ref.model_config.get('model_config', active_ref.model_config)['nc']
    tone_spec = cfg.get('tones', cfg.get('probe_tones', 8))
    if isinstance(tone_spec, int):
        if not 1 <= tone_spec <= nc:
            raise ManagerError('invalid_input', 'Invalid tone count')
        tones = np.linspace(0, nc - 1, tone_spec, dtype=np.int64)
    else:
        tones = as_row_ids(tone_spec)
    if not len(tones) or np.any(tones >= nc):
        raise ManagerError('invalid_input', 'Probe tone out of range')
    symbols = positive_int(cfg.get('probe_symbols', 8), 'probe symbols')
    excluded = set(np.asarray(cfg.get('excluded_rows', ()), dtype=np.int64).tolist())
    requests = {}
    used = set()
    for domain in DOMAINS:
        rows = as_row_ids(rows_by_domain[domain])
        if len(rows) != count:
            raise ManagerError(
                'insufficient_users', 'Probe allocation does not match configured user count'
            )
        if set(rows.tolist()) & (excluded | used):
            raise ManagerError(
                'split_mismatch', 'Probe users overlap excluded users or another domain'
            )
        used.update(rows.tolist())
        # 每个域单独复制并设为只读，防止调用方意外共享或修改数组
        rows.setflags(write=False)
        domain_tones = tones.copy()
        domain_tones.setflags(write=False)
        requests[domain] = ProbeRequest(
            (active_ref, candidate_ref),
            domain,
            rows,
            domain_tones,
            symbols,
            purpose,
            str(opportunity),
        )
    return requests


def _quality(quality):
    """检查效用矩阵为 [N, 2] 且非负。"""
    quality = np.asarray(quality, dtype=np.float64)
    require_shape('quality', quality, (None, 2))
    if np.any(quality < 0):
        raise ManagerError('invalid_input', 'Probe quality must be nonnegative')
    return quality


def paired_effect(quality, eps=1e-12):
    """相对变化 mean(new - old) / mean(old)；旧效用均值过小时返回 None，避免近零除数放大。"""
    quality = _quality(quality)
    if not np.isfinite(eps) or eps <= 0:
        raise ManagerError('invalid_input', 'eps must be positive and finite')
    n = len(quality)
    if not n:
        return EffectEstimate(None, users=0)
    old = float(quality[:, 0].mean())
    if old <= eps:
        return EffectEstimate(None, users=n)
    effect = float(np.mean(quality[:, 1] - quality[:, 0]) / old)
    return EffectEstimate(effect if np.isfinite(effect) else None, users=n)


def bootstrap_interval(quality, seed, repeats=1000, level=0.95, min_users=8, eps=1e-12):
    """按用户配对重采样（新旧不拆开）得到效用变化的区间；用户数不足时返回 (None, None)。"""
    quality = _quality(quality)
    repeats = positive_int(repeats, 'bootstrap repeats')
    minimum = positive_int(min_users, 'minimum validation users')
    if not np.isfinite(level) or not 0 < level < 1:
        raise ManagerError('invalid_input', 'Invalid bootstrap confidence level')
    if len(quality) < minimum or paired_effect(quality, eps).mean is None:
        return None, None
    rng = np.random.default_rng(seed)
    effects = np.empty(repeats, dtype=np.float64)
    # 用循环逐次重采样，重复次数或用户数很大时也不会占用过多内存
    for i in range(repeats):
        sampled = quality[rng.integers(0, len(quality), size=len(quality))]
        estimate = paired_effect(sampled, eps).mean
        if estimate is None:
            return None, None
        effects[i] = estimate
    alpha = (1 - level) / 2
    low, high = np.quantile(effects, [alpha, 1 - alpha])
    return float(low), float(high)


def _known(effect):
    """估计值与区间都存在、有限且 low <= high。"""
    return (
        effect.mean is not None
        and effect.low is not None
        and effect.high is not None
        and np.isfinite([effect.mean, effect.low, effect.high]).all()
        and effect.low <= effect.high
    )


def decide_validation(target, retained, thresholds):
    """两个域合起来给出 pass / fail / unknown。

    pass：target 下界 >= target_gain 且 retained 下界 >= -retained_loss；
    fail：target 上界 < target_gain 或 retained 上界 < -retained_loss；其余为 unknown。
    """
    gain = get_threshold(thresholds, 'target_gain')
    loss = get_threshold(thresholds, 'retained_loss')
    minimum = positive_int(
        get_threshold(thresholds, 'min_validation_users'), 'minimum validation users'
    )
    if not np.isfinite([gain, loss]).all() or gain < 0 or loss < 0:
        raise ManagerError('invalid_input', 'Invalid validation thresholds')
    if not all(_known(e) and e.users >= minimum for e in (target, retained)):
        return 'unknown'
    if target.low >= gain and retained.low >= -loss:
        return 'pass'
    if target.high < gain or retained.high < -loss:
        return 'fail'
    return 'unknown'


def _bound_batch(request, batch):
    """检查探测结果确实对应锁定的请求（模型哈希、用户、频点、形状、回执）。"""
    if len(request.models) != 2:
        raise ManagerError(
            'incompatible_model', 'Paired request must lock old and candidate models'
        )
    old, new = request.models
    if tuple(batch.model_hashes) != (old.decoder_hash, new.decoder_hash):
        raise ManagerError('incompatible_model', 'Probe model hashes do not match locked request')
    rows = as_row_ids(request.rows)
    if not np.array_equal(batch.rows, rows) or not np.array_equal(batch.tones, request.tones):
        raise ManagerError('invalid_input', 'Probe row/tone order does not match request')
    require_shape(
        'probe received', batch.received, (len(rows), 2, len(request.tones), request.symbols)
    )
    if not np.iscomplexobj(batch.received):
        raise ManagerError('invalid_input', 'Probe received must be complex observations')
    if not np.isfinite(batch.noise_power) or batch.noise_power <= 0:
        raise ManagerError('invalid_input', 'Positive finite probe noise power is required')
    if not batch.receipt_id:
        raise ManagerError('invalid_input', 'Probe receipt is required')


def validate_candidate(request, probe_result, cfg, window):
    """根据两个域的探测结果生成 ValidationReport（绑定候选与父版本的 decoder 哈希）。

    缺少某个域或噪声功率超出校准范围时结果为 unknown；数组格式错误或身份不匹配直接报错。
    报告有效期为 validation_ttl 个服务窗口。
    """
    if not isinstance(request, dict) or not request or set(request) - set(DOMAINS):
        raise ManagerError('invalid_input', 'Expected a target/retained request mapping')
    if not isinstance(probe_result, dict) or set(probe_result) - set(DOMAINS):
        raise ManagerError('invalid_input', 'Expected a target/retained probe mapping')
    if type(window) is not int or window < 0:
        raise ManagerError('invalid_input', 'Invalid validation window')
    first = next(iter(request.values()))
    if len(first.models) != 2:
        raise ManagerError('incompatible_model', 'Probe model pair is missing')
    old, new = first.models
    from .model_io import verify_compatible

    verify_compatible(new, old, old.encoder_hash)
    minimum = positive_int(get_threshold(cfg, 'min_validation_users'), 'minimum validation users')
    effects = {domain: EffectEstimate(None) for domain in DOMAINS}
    rows_used = {}
    receipts = []
    all_rows = set()
    calibrated = True
    bounds = cfg.get('calibrated_noise_range', cfg.get('noise_power_range'))
    if bounds is not None:
        if (
            len(bounds) != 2
            or not np.isfinite(bounds).all()
            or bounds[0] < 0
            or bounds[1] < bounds[0]
        ):
            raise ManagerError('invalid_input', 'Invalid calibrated noise range')
    for domain in DOMAINS:
        req = request.get(domain)
        if req is None:
            continue
        if (
            req.domain != domain
            or tuple((r.id, r.encoder_hash, r.decoder_hash, r.preprocess_id) for r in req.models)
            != tuple((r.id, r.encoder_hash, r.decoder_hash, r.preprocess_id) for r in first.models)
            or req.purpose != first.purpose
            or req.opportunity_id != first.opportunity_id
            or not np.array_equal(req.tones, first.tones)
            or req.symbols != first.symbols
        ):
            raise ManagerError(
                'incompatible_model', 'Domains were not measured under one locked model/probe plan'
            )
        rows = as_row_ids(req.rows)
        if all_rows & set(rows.tolist()):
            raise ManagerError('split_mismatch', 'Domain users overlap')
        all_rows.update(rows.tolist())
        if domain not in probe_result:
            continue
        batch = probe_result[domain]
        _bound_batch(req, batch)
        rows_used[domain] = rows.tolist()
        if batch.receipt_id in receipts:
            raise ManagerError('invalid_input', 'Probe receipt reused across domains')
        receipts.append(batch.receipt_id)
        if bounds is not None and not bounds[0] <= batch.noise_power <= bounds[1]:
            calibrated = False
            continue
        from ..env.measurement import estimate_probe_quality

        quality = estimate_probe_quality(batch.received, batch.noise_power)
        estimate = paired_effect(quality, get_threshold(cfg, 'eps'))
        # 每个域单独派生确定性种子，与调用顺序无关
        seed_text = f"{cfg.get('seed', 17)}:{first.opportunity_id}:{domain}"
        seed = int.from_bytes(hashlib.sha256(seed_text.encode()).digest()[:8], 'big')
        low, high = bootstrap_interval(
            quality,
            seed,
            get_threshold(cfg, 'bootstrap_repeats'),
            get_threshold(cfg, 'bootstrap_level'),
            minimum,
            get_threshold(cfg, 'eps'),
        )
        effects[domain] = EffectEstimate(estimate.mean, low, high, estimate.users)
    outcome = (
        decide_validation(effects['target'], effects['retained'], cfg) if calibrated else 'unknown'
    )
    ttl = positive_int(get_threshold(cfg, 'validation_ttl'), 'validation TTL')
    report_payload = [
        old.decoder_hash,
        new.decoder_hash,
        old.id,
        new.id,
        first.purpose,
        first.opportunity_id,
        receipts,
        rows_used,
        window,
    ]
    report_id = hashlib.sha256(json.dumps(report_payload, sort_keys=True).encode()).hexdigest()
    return ValidationReport(
        report_id,
        new.decoder_hash,
        old.decoder_hash,
        effects['target'],
        effects['retained'],
        outcome,
        rows_used,
        window,
        window + ttl,
    )


def decide_postcheck(report, rollback_threshold=-0.05):
    """上线后检查：决定 keep / rollback / unknown。

    任一域变化的上界低于回退阈值（如 -5%）则 rollback；两个域的下界都不低于阈值则 keep；
    其余为 unknown。
    """
    # 阈值写 0.05 或 -0.05 都可以，统一按"下降 5%"处理
    if not np.isfinite(rollback_threshold) or rollback_threshold == 0:
        raise ManagerError('invalid_input', 'Rollback threshold must be finite and nonzero')
    rollback_threshold = -abs(rollback_threshold)
    effects = (report.target, report.retained)
    if any(_known(e) and e.high < rollback_threshold for e in effects):
        return 'rollback'
    if all(_known(e) and e.low >= rollback_threshold for e in effects):
        return 'keep'
    return 'unknown'
