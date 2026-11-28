"""工具执行器：固定的工具注册表 + 统一的预留 / 执行 / 结算流程。

每次调用：预估消耗并预留 → 检查参数 → 执行真实工作 → 按实际消耗结算 → 写回执和证据。
只有 ManagerError 会被记为"工具失败"；其他异常属于程序错误，直接抛出让本轮失败。
"""

import time
from dataclasses import asdict

import numpy as np

from ..core.state import Phase
from ..core.thresholds import get_threshold
from ..core.types import Cost, ManagerError, ToolResult, public_summary
from ..env.measurement import beam_from_csi
from ..tools import audit, model_io, update, validation
from .ledger import assert_runtime_invariants, estimate_cost

# 每个工具的参数名与类型；调用时必须恰好提供这些参数
TOOL_ARGS = {
    'collect': {'source': str, 'purpose': str},
    'audit': {},
    'repair': {'source': str},
    'fit': {'mode': str, 'parent_id': str},
    'validate': {'candidate_id': str, 'attempt': int},
    'activate': {'candidate_id': str, 'validation_id': str, 'expected_active_id': str},
    'postcheck': {'active_id': str, 'parent_id': str},
    'rollback': {'expected_active_id': str, 'reason': str},
}


def check_arguments(action):
    """参数名必须与 TOOL_ARGS 完全一致，参数值类型必须匹配（bool 不算 int）。"""
    schema = TOOL_ARGS.get(action.name)
    if schema is None or not isinstance(action.args, dict) or set(action.args) != set(schema):
        raise ManagerError('invalid_input', 'Invalid tool arguments')
    for name, kind in schema.items():
        value = action.args[name]
        if type(value) is not kind:
            raise ManagerError('invalid_input', f'Argument {name} must be {kind.__name__}')


class ToolExecutor:
    """持有账本、模拟器、阈值和配置；工具方法只返回公共摘要，不返回模型或数组。"""

    def __init__(self, runtime, simulator, thresholds, cfg):
        self.runtime, self.simulator, self.thresholds = runtime, simulator, thresholds
        self.cfg = cfg
        self.inputs = {}
        self.feedback = {}
        self.references = {}
        self.audit_report = None
        self.actual = Cost()

    def execute(self, action):
        """执行一个动作并返回 ToolResult。

        非法或超预算的请求在还有调用额度时也占用一次调用；同一 request_id 重放不会重复执行。
        """
        rt = self.runtime
        reservation = None
        started = time.monotonic()
        self.actual = Cost(calls=1)
        try:
            try:
                maximum = estimate_cost(action, rt)
            except ManagerError:
                maximum = Cost(calls=1)
            reservation = rt.reserve(action.request_id, action, maximum)
            if isinstance(reservation, ToolResult):
                return reservation
            check_arguments(action)
            result = getattr(self, action.name)(**action.args)
            result = ToolResult('ok', result.get('id'), result, self.actual)
        except ManagerError as exc:
            # 只有声明过的 ManagerError 记为工具失败；其他异常是程序错误，
            # 直接抛出，让本轮明确失败而不是被当成正常的工具失败。
            code = exc.code
            result = ToolResult('failed', error_code=code, public_summary={'error_code': code})
            if reservation is None and action.request_id not in rt.requests and not rt.stopped:
                # 非法或超预算的请求，只要还有调用额度也要占用一次调用
                try:
                    reservation = rt.reserve(action.request_id, action, Cost(calls=1))
                except (ManagerError, TypeError, ValueError):
                    pass
        elapsed = time.monotonic() - started
        actual = Cost(**{**asdict(self.actual), 'seconds': elapsed})
        if reservation is not None and not isinstance(reservation, ToolResult):
            rt.settle(reservation, actual, result.status)
            result = ToolResult(
                result.status, result.payload_id, result.public_summary, actual, result.error_code
            )
            rt.results[action.request_id] = result
        rt.evidence.last_tool = {
            'name': action.name,
            'status': result.status,
            'error_code': result.error_code,
        }
        assert_runtime_invariants(rt)
        return result

    def collect(self, source, purpose):
        """采集普通输入、编码成码字，并从指定来源再测一次参考标签（train 或 audit 用户）。"""
        if purpose not in ('train', 'audit') or source not in ('A', 'B'):
            raise ManagerError('invalid_input', 'Invalid source/purpose')
        rt = self.runtime
        rows = getattr(rt.plan, purpose)
        rt.claim_rows(rows.rows, purpose, 'collect-' + purpose, dry_run=True)
        measured = self.simulator.input_for(rows, 'collect-' + purpose, window=rt.window)
        feedback = model_io.encode_feedback(rt.models[rt.active_ref.id], measured)
        refs = self.simulator.reference_for(
            measured.batch_id, source, purpose, 'collect-' + purpose, window=rt.window
        )
        self.actual = Cost(references=len(rows), calls=1)
        rt.claim_rows(rows.rows, purpose, 'collect-' + purpose)
        self.inputs[purpose] = measured
        self.feedback[purpose] = feedback
        self.references[purpose] = refs
        setattr(rt.evidence, purpose + '_id', refs.reference_id)
        return {'id': refs.reference_id, 'count': len(rows), 'source': source}

    def _require_collected(self, *purposes):
        """检查指定用途的输入和参考标签都已采集。"""
        missing = [p for p in purposes if p not in self.inputs or p not in self.references]
        if missing:
            raise ManagerError('invalid_input', 'Collect references first: ' + ', '.join(missing))

    def audit(self):
        """审计训练参考与独立审计参考，把公共摘要写进证据。"""
        self._require_collected('train', 'audit')
        self.audit_report = audit.audit_training_batch(
            self.inputs['train'],
            self.references['train'],
            self.inputs['audit'],
            self.references['audit'],
            {**self.thresholds, 'current_window': self.runtime.window},
        )
        self.runtime.evidence.audit = public_summary(self.audit_report)
        return self.runtime.evidence.audit

    def repair(self, source):
        """对审计选出的训练用户从来源 B 复测一次标签并替换，然后重新审计。

        复测沿用原训练输入的 x 和尺度（子批次），只换标签；每轮最多一次。
        """
        if source != 'B' or self.runtime.evidence.repair_done:
            raise ManagerError('invalid_input', 'Repair source/repetition invalid')
        if self.audit_report is None:
            raise ManagerError('invalid_input', 'Repair requires a completed audit')
        rows = audit.select_repair_rows(self.audit_report, self.cfg.budget.repair_users)
        self.runtime.claim_rows(rows, 'repair', 'repair')
        # 复测只重测标签：沿用原普通输入的 x 和尺度；
        # 子批次 ID "<训练输入ID>:repair" 把复测绑定到原输入。
        subset = self.simulator.subset_input(self.inputs['train'].batch_id, rows, 'repair')
        refs = self.simulator.reference_for(
            subset.batch_id, source, 'repair', 'repair', window=self.runtime.window
        )
        self.actual = Cost(references=len(rows), calls=1)
        self.references['train'] = audit.replace_references(self.references['train'], refs)
        self.runtime.evidence.repair_done = True
        return self.audit()

    def fit(self, mode, parent_id):
        """训练一个 decoder 候选。

        第 1 个候选必须用 screened_mse，第 2 个必须用 residual_weighted
        （预先固定，不看验证结果调参）；
        训练前重新审计一次，标签已过期或不足时拒绝。成功后保存并登记候选。
        """
        self._require_collected('train', 'audit')
        rt = self.runtime
        if parent_id != rt.active_ref.id or mode not in ('screened_mse', 'residual_weighted'):
            raise ManagerError('incompatible_model', 'Invalid parent/mode')
        attempt = rt.budget.candidates_started + 1
        expected_mode = 'screened_mse' if attempt == 1 else 'residual_weighted'
        if mode != expected_mode:
            raise ManagerError('invalid_input', 'Training plan differs from predeclared attempt')
        fresh = audit.audit_training_batch(
            self.inputs['train'],
            self.references['train'],
            self.inputs['audit'],
            self.references['audit'],
            {**self.thresholds, 'current_window': rt.window},
        )
        if fresh.conflict or not fresh.sufficient:
            raise ManagerError('stale_evidence', 'Labels no longer usable')
        self.audit_report = fresh
        batch = audit.make_training_batch(
            self.feedback['train'], self.references['train'], self.audit_report, mode
        )
        rt.evidence.candidate = None
        rt.evidence.validation = None
        self.actual = Cost(candidates=1, calls=1)

        def progress(step):
            self.actual = Cost(candidates=1, steps=step, calls=1)

        result = update.train_decoder_candidate(
            rt.models[parent_id],
            batch,
            {
                'steps': self.cfg.budget.update_steps,
                'batch_size': self.cfg.update.batch_size,
                'learning_rate': self.cfg.update.learning_rate,
                'device': self.cfg.run.device,
            },
            self.cfg.run.seed + attempt,
            time.monotonic() + rt.remaining()['seconds'],
            progress,
        )
        self.actual = Cost(candidates=1, steps=result.steps, calls=1)
        if result.status != 'ok':
            rt.evidence.fit_failed = True
            raise ManagerError(result.error_code or 'training_failed', 'Candidate failed')
        rt.evidence.fit_failed = False
        result.model_ref = model_io.save_candidate(
            result.model,
            rt.active_ref,
            {
                'attempt': attempt,
                'mode': mode,
                'steps': result.steps,
                'rows': batch.rows.tolist(),
                'seed': self.cfg.run.seed + attempt,
            },
            rt.output / 'candidates' / f'candidate-{attempt}',
        )
        ref = rt.register_candidate(result)
        rt.evidence.candidate = {'id': ref.id, 'decoder_hash': ref.decoder_hash}
        rt.evidence.candidate_attempt = attempt
        return {'id': ref.id, 'steps': result.steps, 'encoder_unchanged': result.encoder_unchanged}

    def _probes(self, active, candidate, rows, purpose, opportunity):
        """对两个域做配对探测（旧/新模型重建 → 波束 → 有噪接收），返回验证报告。"""
        rt = self.runtime
        cfg = {
            **self.thresholds,
            'validation_users': len(rows['target']),
            'min_validation_users': self.thresholds['min_validation_users'],
            'probe_tones': self.cfg.probe.tones,
            'probe_symbols': self.cfg.probe.symbols,
            'bootstrap_repeats': self.cfg.probe.bootstrap_repeats,
            'seed': self.cfg.run.seed,
            'purpose': purpose,
            'excluded_rows': [
                row for row, uses in rt.row_uses.items() if uses & {'train', 'audit', 'validate'}
            ],
        }
        requests = validation.make_probe_request(candidate, active, rows, cfg, opportunity)
        batches = {}
        for request in requests.values():
            rt.claim_rows(
                request.rows,
                'post' if purpose == 'post' else 'validate',
                str(opportunity),
                dry_run=True,
            )
        for domain, request in requests.items():
            measured = self.simulator.input_for(
                request.rows, str(opportunity) + '-' + domain, window=rt.window
            )
            fb = model_io.encode_feedback(rt.models[active.id], measured)
            beams = np.stack(
                [
                    beam_from_csi(model_io.decode_feedback(rt.models[m.id], fb))
                    for m in (active, candidate)
                ],
                axis=1,
            )
            batches[domain] = self.simulator.probe_for(request, beams)
            self.actual = Cost(probes=self.actual.probes + 2 * len(request.rows), calls=1)
            rt.claim_rows(
                request.rows, 'post' if purpose == 'post' else 'validate', str(opportunity)
            )
        return validation.validate_candidate(requests, batches, cfg, rt.window)

    def validate(self, candidate_id, attempt):
        """用该候选专属的新验证用户做一次独立功能验证；每个候选只能验证一次。"""
        rt = self.runtime
        if type(attempt) is not int or attempt != rt.evidence.candidate_attempt - 1:
            raise ManagerError('invalid_input', 'Invalid validation attempt')
        if (
            candidate_id != (rt.evidence.candidate or {}).get('id')
            or candidate_id in rt.evidence.validated_candidates
        ):
            raise ManagerError('invalid_input', 'Candidate not current or already validated')
        rt.evidence.validated_candidates.append(candidate_id)
        candidate = rt.candidates[candidate_id]
        rows = {
            'target': rt.plan.target_validation[attempt],
            'retained': rt.plan.retained_validation[attempt],
        }
        report = self._probes(rt.active_ref, candidate, rows, 'validate', f'validation-{attempt}')
        rt.validations[report.report_id] = report
        rt.evidence.validation = public_summary(report)
        return rt.evidence.validation

    def activate(self, **kwargs):
        """把通过验证的候选真正切换为活动模型。"""
        return self.runtime.activate(**kwargs)

    def postcheck(self, active_id, parent_id):
        """上线后检查：下一个服务窗口用预留的服务片用户比较新模型与父模型。

        结果为 keep / rollback / unknown，写入证据并进入 POSTCHECKED 阶段。
        """
        rt = self.runtime
        if (
            active_id != rt.active_ref.id
            or parent_id != rt.parent_ref.id
            or rt.evidence.activated_window is None
            or rt.window <= rt.evidence.activated_window
        ):
            raise ManagerError('invalid_input', 'Postcheck requires next service window')
        rows = {'target': rt.plan.target_post, 'retained': rt.plan.retained_post}
        report = self._probes(rt.parent_ref, rt.active_ref, rows, 'post', 'postcheck')
        decision = validation.decide_postcheck(
            report, get_threshold(self.thresholds, 'rollback_threshold')
        )
        rt.evidence.postcheck = {'decision': decision, **public_summary(report)}
        rt.set_phase(Phase.POSTCHECKED)
        return rt.evidence.postcheck

    def rollback(self, **kwargs):
        """回退到父模型。"""
        return self.runtime.rollback(**kwargs)
