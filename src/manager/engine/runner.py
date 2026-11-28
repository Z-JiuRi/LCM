"""一轮实验的主循环：服务窗口 → 监测 → 管理决策 → 执行工具，直到结束。

私有评分（用准确 H 计算）与公共状态分开：评分只写 private/scores.jsonl，
从不写入 runtime.evidence，也不会被策略看到。
"""

import json
from dataclasses import dataclass
from pathlib import Path

import torch

from ..core.config import experiment_dir, experiments_root, resolve_config, validate_config
from ..core.records import append_event, create_run_dir, file_hash, save_summary, write_config
from ..core.state import Phase
from ..core.thresholds import load_frozen_thresholds
from ..core.types import Control, ManagerError, ModelRef
from ..env.parcels import ParcelStore, export_rows, load_manifest, make_episode_plan
from ..env.simulator import Simulator
from ..evaluation.scoring import score_service
from ..evaluation.summarize import summarize_episode
from ..policies.base import build_policy
from ..tools import model_io, monitoring
from .executor import ToolExecutor
from .ledger import Runtime


@dataclass
class EpisodeContext:
    """一轮实验运行时需要的全部对象（数据、模拟器、账本、执行器、策略、日志缓冲）。"""

    cfg: object
    store: object
    simulator: object
    runtime: object
    tools: object
    policy: object
    thresholds: dict
    output: Path
    alarm_state: object = None
    events: list = None
    scores: list = None
    data_noise_power: float = 0.0


def _source_hashes():
    """manager 包内所有源码文件（不含测试）的哈希，写入配置快照以便复现。"""
    package = Path(__file__).resolve().parents[1]
    return {
        str(p.relative_to(package)): file_hash(p)
        for p in sorted(package.rglob('*.py'))
        if 'tests' not in p.relative_to(package).parts
    }


def build_episode(cfg):
    """按配置搭建一轮实验，但不开始服务。

    校验配置与地块清单 → 加载并核对已登记的基础模型 → 加载冻结阈值 →
    冻结用户分配 → 创建运行目录 → 构建模拟器、账本、执行器和策略 → 写配置快照与 rows.json。
    非 smoke 模式要求基础模型已显式验收（training_acceptance=accepted）。
    """
    manifest = load_manifest(cfg.paths.split_manifest)
    validate_config(cfg, manifest)
    if not all((cfg.paths.model_args, cfg.paths.base_checkpoint, cfg.paths.model_manifest)):
        raise ManagerError('invalid_input', 'Register a base model before running')
    spec = model_io.load_model_spec(cfg.paths.model_args, cfg.paths.model_manifest)
    metadata = spec['metadata']
    if file_hash(cfg.paths.base_checkpoint) != metadata['checkpoint_sha256']:
        raise ManagerError('incompatible_model', 'Base checkpoint hash changed')
    if cfg.run.mode != 'smoke' and metadata.get('training_acceptance') != 'accepted':
        raise ManagerError(
            'invalid_input', 'Base training must be explicitly reviewed outside smoke'
        )
    torch.set_num_threads(cfg.run.threads)
    torch.manual_seed(cfg.run.seed)
    model = model_io.build_model(spec, cfg.run.device)
    model_io.load_weights(model, cfg.paths.base_checkpoint)
    model.eval()
    reference_power = float(metadata['noise_reference_power'])
    if reference_power <= 0:
        raise ManagerError('invalid_input', 'Invalid base noise reference')
    data_noise_power = reference_power * 10 ** (-cfg.noise.data_snr_db / 10)
    thresholds = load_frozen_thresholds(cfg.paths.thresholds_file, spec, cfg.run.mode)
    if cfg.run.mode == 'smoke':
        thresholds.update(
            min_train_users=cfg.budget.min_train_users,
            min_validation_users=cfg.budget.validation_users,
        )
    elif (
        cfg.budget.validation_users < thresholds['min_validation_users']
        or cfg.budget.min_train_users < thresholds['min_train_users']
    ):
        raise ManagerError('invalid_input', 'Configured sample minimum weakens frozen calibration')
    thresholds.update(bootstrap_repeats=cfg.probe.bootstrap_repeats)
    if any(spec.get(k) != cfg.model[k] for k in ('channel', 'nt', 'nc', 'cr')):
        raise ManagerError('incompatible_model', 'Model shape differs from run configuration')
    if (
        model_io.hash_module(model.encoder) != metadata['encoder_hash']
        or model_io.hash_module(model.decoder) != metadata['decoder_hash']
    ):
        raise ManagerError('incompatible_model', 'Registered model state hashes differ')
    store = ParcelStore(cfg.paths.data_root, manifest)
    try:
        plan = make_episode_plan(store, cfg)
        out = create_run_dir(experiments_root(cfg), experiment_dir(cfg).name)
    except Exception:
        store.close()
        raise
    ref = ModelRef(
        'base',
        str(Path(cfg.paths.base_checkpoint).resolve()),
        model.model_config,
        model_io.hash_module(model.encoder),
        model_io.hash_module(model.decoder),
        cfg.transform_id,
    )
    runtime = Runtime(ref, plan, cfg.budget, out)
    runtime.models['base'] = model
    simulator = Simulator(
        store,
        plan,
        # 事件默认与管理同时开始，除非配置显式给出 start_window
        {'start_window': cfg.schedule.management_start, **cfg.event},
        {
            'reference_power': reference_power,
            'measurement_variance': reference_power * 10 ** (-cfg.noise.measurement_snr_db / 10),
            'probe_noise_power': data_noise_power,
            'seed': cfg.run.seed,
        },
    )
    tools = ToolExecutor(runtime, simulator, thresholds, cfg)
    options = dict(
        management_start=cfg.schedule.management_start,
        post_users=cfg.budget.post_users,
        repair_users=cfg.budget.repair_users,
        validation_users=cfg.budget.validation_users,
    )
    policy = build_policy(cfg.run.policy, thresholds, options)
    write_config(
        out / 'config.json',
        resolve_config(cfg),
        {
            'checkpoint': file_hash(cfg.paths.base_checkpoint),
            'split_manifest': file_hash(cfg.paths.split_manifest),
            'source': _source_hashes(),
        },
    )
    export_rows(plan, out / 'rows.json')
    return EpisodeContext(
        cfg,
        store,
        simulator,
        runtime,
        tools,
        policy,
        thresholds,
        out,
        events=[],
        scores=[],
        data_noise_power=data_noise_power,
    )


def serve_window(context, service_rows=None):
    """用当前活动模型服务一个窗口（目标域 + 保留域），并做监测与私有评分。

    推理失败触发公共保护：若当前不是基础模型则立即回退并结束管理；是基础模型则直接报错。
    """
    c = context
    rt = c.runtime
    domains = {'target': rt.plan.target_service, 'retained': rt.plan.retained_service}
    alarm_report = None
    for domain, rows in domains.items():
        rt.claim_rows(rows.rows, 'service', 'window-' + str(rt.window))
        measured = c.simulator.input_for(rows, f'service-{rt.window}-{domain}', window=rt.window)
        try:
            fb = model_io.encode_feedback(rt.models[rt.active_ref.id], measured)
            hhat = model_io.decode_feedback(rt.models[rt.active_ref.id], fb)
        except (ManagerError, RuntimeError, ValueError) as exc:
            protection = {
                'inference_failed': True,
                'window': rt.window,
                'error_code': getattr(exc, 'code', 'inference_failed'),
            }
            if monitoring.should_emergency_hold(protection, c.cfg):
                if rt.active_ref.id == rt.base_ref.id:
                    raise
                rt.rollback(rt.active_ref.id, 'public_inference_failure')
                rt.finish('emergency_rollback')
                append_event(c.output / 'public/protection.jsonl', protection)
                fb = model_io.encode_feedback(rt.models[rt.active_ref.id], measured)
                hhat = model_io.decode_feedback(rt.models[rt.active_ref.id], fb)
            else:
                raise
        if domain == 'target':
            alarm_report = monitoring.monitor_window(
                rt.models[rt.active_ref.id], measured, fb, c.thresholds
            )
        basehat = model_io.decode_feedback(rt.models[rt.base_ref.id], fb)
        # 以下是私有评分，结果绝不写入 rt.evidence
        raw = c.store.read_physical(rows)
        score = score_service(
            {
                'reconstruction': hhat,
                'noise_power': c.data_noise_power,
                'window': rt.window,
                'domain': domain,
                'active_id': rt.active_ref.id,
                'rows': rows.rows,
            },
            raw,
            basehat,
        )
        c.scores.append(score)
        append_event(c.output / 'private/scores.jsonl', score)
    c.alarm_state = monitoring.update_alarm(c.alarm_state, alarm_report)
    rt.alarm = bool(getattr(c.alarm_state, 'triggered', getattr(c.alarm_state, 'alarm', False)))
    rt.evidence.monitor = alarm_report
    append_event(c.output / 'public/monitor.jsonl', alarm_report)
    return alarm_report


def run_management(context):
    """在本窗口内循环"决策 → 执行"，直到策略返回 hold 或 stop；循环次数受调用上限约束。"""
    c = context
    rt = c.runtime
    # 用调用上限而不是无限 while 循环约束管理动作数
    for _ in range(c.cfg.budget.call_limit + 2):
        action = c.policy.decide(rt.public_state())
        if isinstance(action, Control):
            if action.name == 'stop' and not rt.stopped:
                rt.finish(action.reason)
            return {'control': action.name, 'reason': action.reason}
        result = c.tools.execute(action)
        c.policy.on_result(action, result)
        event = {
            'sequence': len(c.events),
            'window': rt.window,
            'tool': action.name,
            'request_id': action.request_id,
            'status': result.status,
            'summary': result.public_summary,
            'error_code': result.error_code,
        }
        c.events.append(event)
        append_event(c.output / 'public/events.jsonl', event)
    rt.finish('iteration_limit')
    return {'control': 'stop', 'reason': 'iteration_limit'}


def run_episode(cfg):
    """完整跑一轮：逐个服务窗口推进并管理；若最后一个窗口才上线，额外服务一个窗口做上线后检查。

    结束后汇总事件、回执和私有评分写 summary.json；异常时写失败摘要再抛出。
    """
    c = build_episode(cfg)
    rt = c.runtime
    try:
        for _ in range(cfg.schedule.windows):
            rt.advance_window()
            serve_window(c)
            if not rt.stopped:
                run_management(c)
        if rt.phase == Phase.AWAIT_POSTCHECK and not rt.stopped:
            rt.advance_window()
            serve_window(c)
            run_management(c)
        if not rt.stopped:
            rt.finish('service_complete')
        receipts = []
        path = c.output / 'public/receipts.jsonl'
        if path.exists():
            receipts = [json.loads(line) for line in path.read_text().splitlines()]
        summary = summarize_episode(c.events, c.scores, receipts)
        summary.update(
            status='complete',
            active_id=rt.active_ref.id,
            finish_reason=rt.evidence.finish_reason,
            mode=cfg.run.mode,
            parcel_id=cfg.run.parcel_id,
            seed=cfg.run.seed,
            policy=cfg.run.policy,
            calibration=c.thresholds['calibration_status'],
        )
        save_summary(c.output / 'summary.json', summary)
        c.store.close()
        return summary
    except Exception as exc:
        save_summary(
            c.output / 'summary.json',
            {
                'status': 'failed',
                'error_code': getattr(exc, 'code', 'execution_error'),
                'message': str(exc),
                'active_id': rt.active_ref.id,
                'budget': rt.budget,
            },
        )
        raise
    finally:
        c.store.close()


def run_suite(configs):
    """按顺序跑多个配置；单个失败会记录下来，不会自动换种子重跑。"""
    results = []
    for cfg in configs:
        try:
            results.append(run_episode(cfg))
        except Exception as exc:
            results.append({'status': 'failed', 'exp_name': cfg.run.exp_name, 'message': str(exc)})
    return results
