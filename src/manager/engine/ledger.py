"""串行执行账本 Runtime：预算预留与结算、用户用途登记、模型版本、上线与回退。

账本是公共状态的唯一写入方；策略只拿 public_state() 的深拷贝。
单进程实现：不提供数据库事务，也不保证跨进程/跨机器的恰好一次执行。
"""

import hashlib
import json
import math
import time
from copy import deepcopy
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

from ..core.constants import probe_records
from ..core.records import write_receipt
from ..core.state import Evidence, Phase, PublicState, check_transition
from ..core.types import BudgetState, Cost, ManagerError

_FIELDS = {
    'references': 'references_used',
    'probes': 'probes_used',
    'candidates': 'candidates_started',
    'steps': 'steps_used',
    'calls': 'calls_used',
    'seconds': 'management_seconds',
}


@dataclass
class Reservation:
    """一次工具调用的资源预留：请求 ID、参数指纹、最大消耗、开始时间。"""

    request_id: str
    fingerprint: str
    maximum: Cost
    started: float


class Runtime:
    """一轮实验的执行账本；模型对象、数据集和模拟器都不暴露给策略。"""

    def __init__(self, base_ref, plan, budget_cfg, output):
        """base_ref：基础模型身份；plan：EpisodePlan；budget_cfg：配置的 budget 组；
        output：本轮运行目录。初始时活动模型与回退目标都是 base。
        """
        self.active_ref = base_ref
        self.parent_ref = base_ref
        self.base_ref = base_ref
        self.plan = plan
        self.cfg = budget_cfg
        self.output = Path(output)
        self.budget = BudgetState()
        self.models = {}
        self.candidates = {}
        self.validations = {}
        self.requests = {}
        self.results = {}
        self.row_uses = {}
        self.window = 0
        self.phase = Phase.OBSERVE
        self.alarm = False
        self.evidence = Evidence()
        self.stopped = False
        self.limits = dict(
            references=budget_cfg.reference_limit,
            probes=budget_cfg.probe_limit,
            candidates=budget_cfg.candidate_limit,
            steps=budget_cfg.candidate_limit * budget_cfg.update_steps,
            calls=budget_cfg.call_limit,
            seconds=budget_cfg.management_seconds,
        )

    def remaining(self):
        """各预算维度的剩余量（上限 - 已用 - 尚未结算的预留），不小于 0。"""
        return {
            key: max(
                0,
                limit
                - getattr(self.budget, attr)
                - sum(getattr(r.maximum, key) for r in self.budget.reserved.values()),
            )
            for key, attr in _FIELDS.items()
            for limit in [self.limits[key]]
        }

    def public_state(self):
        """生成给策略看的 PublicState（证据为深拷贝）。"""
        return PublicState(
            self.active_ref.id,
            self.parent_ref.id,
            self.window,
            self.alarm,
            self.phase,
            self.remaining(),
            deepcopy(self.evidence),
            self.stopped,
        )

    def reserve(self, request_id, action, max_cost):
        """在执行前预留资源。

        同一 request_id、同一参数重放时直接返回已有结果；同 ID 不同参数报错；
        剩余预算不足或管理时限已到时拒绝，不执行。
        """
        fingerprint = hashlib.sha256(
            json.dumps(
                {'name': action.name, 'args': action.args}, sort_keys=True, allow_nan=False
            ).encode()
        ).hexdigest()
        if request_id in self.requests:
            if self.requests[request_id] != fingerprint:
                raise ManagerError('invalid_input', 'Request ID reused with different arguments')
            if request_id in self.results:
                return self.results[request_id]
            raise ManagerError('invalid_input', 'Request is still in progress')
        if self.stopped:
            raise ManagerError('invalid_input', 'Episode management finished')
        validate_cost(max_cost)
        remaining = self.remaining()
        if any(
            getattr(max_cost, key) < 0 or getattr(max_cost, key) > remaining[key] for key in _FIELDS
        ):
            raise ManagerError('insufficient_budget', 'Operation exceeds remaining budget')
        if remaining['seconds'] <= 0:
            raise ManagerError('timeout', 'Management deadline reached')
        reservation = Reservation(request_id, fingerprint, max_cost, time.monotonic())
        self.requests[request_id] = fingerprint
        self.budget.reserved[request_id] = reservation
        return reservation

    def settle(self, reservation, actual_cost, status):
        """按实际消耗结算预留（失败也结算已发生的部分），写入回执；实际消耗不得超过预留。"""
        if reservation.request_id not in self.budget.reserved:
            raise ManagerError('invalid_input', 'Reservation already settled')
        validate_cost(actual_cost)
        for key in _FIELDS:
            if key != 'seconds' and getattr(actual_cost, key) > getattr(reservation.maximum, key):
                raise ManagerError('invalid_input', 'Actual cost violates reservation')
        for key, attr in _FIELDS.items():
            setattr(self.budget, attr, getattr(self.budget, attr) + getattr(actual_cost, key))
        del self.budget.reserved[reservation.request_id]
        receipt = dict(
            request_id=reservation.request_id,
            status=status,
            cost=asdict(actual_cost),
            window=self.window,
            active_id=self.active_ref.id,
        )
        write_receipt(self.output / 'public/receipts.jsonl', receipt)
        return receipt

    def claim_rows(self, rows, purpose, request_id, dry_run=False):
        """登记用户用途，保证 train / audit / validate 互不重叠。

        repair 必须是已有训练用户；service / post 可以重复服务。dry_run=True 只检查不登记。
        """
        values = np.asarray(rows)
        if (
            values.ndim != 1
            or values.dtype.kind not in 'iu'
            or len(set(values.tolist())) != len(values)
            or np.any(values < 0)
        ):
            raise ManagerError('invalid_input', 'Invalid or duplicate user IDs')
        if self.plan is not None:
            sets = {
                'train': self.plan.train.rows,
                'repair': self.plan.train.rows,
                'audit': self.plan.audit.rows,
                'validate': np.concatenate(
                    [s.rows for s in self.plan.target_validation + self.plan.retained_validation]
                ),
                'service': np.concatenate(
                    [self.plan.target_service.rows, self.plan.retained_service.rows]
                ),
                'post': np.concatenate([self.plan.target_post.rows, self.plan.retained_post.rows]),
            }
            if purpose not in sets or not set(values.tolist()).issubset(
                set(sets[purpose].tolist())
            ):
                raise ManagerError('split_mismatch', 'Users outside assigned episode role')
        for row in rows:
            used = self.row_uses.get(int(row), set())
            if purpose == 'repair':
                if 'train' not in used:
                    raise ManagerError('split_mismatch', 'Repair requires training user')
            elif purpose in ('train', 'audit', 'validate'):
                if used:
                    raise ManagerError('split_mismatch', 'User already consumed')
            elif purpose in ('service', 'post'):
                if used - {'service', 'post'}:
                    raise ManagerError('split_mismatch', 'Service overlaps another role')
            else:
                raise ManagerError('invalid_input', 'Unknown row purpose')
        if not dry_run:
            for row in rows:
                self.row_uses.setdefault(int(row), set()).add(
                    'train' if purpose == 'repair' else purpose
                )

    def register_candidate(self, result):
        """登记训练成功、encoder 未变、与活动模型兼容且权重文件存在的候选。"""
        if result.status != 'ok' or result.model_ref is None or not result.encoder_unchanged:
            raise ManagerError('training_failed', 'Not a completed compatible candidate')
        from ..tools.model_io import verify_compatible

        verify_compatible(result.model_ref, self.active_ref, self.active_ref.encoder_hash)
        if not Path(result.model_ref.checkpoint_path).is_file():
            raise ManagerError('io_error', 'Missing candidate checkpoint')
        self.candidates[result.model_ref.id] = result.model_ref
        self.models[result.model_ref.id] = result.model
        return result.model_ref

    def activate(self, candidate_id, validation_id, expected_active_id):
        """真正切换活动 decoder。

        条件：验证结果为 pass、绑定的候选/父版本哈希与当前一致、报告未过期、
        剩余预算还够一次上线后检查和可能的回退、候选模型可以正常前向。
        """
        if expected_active_id != self.active_ref.id:
            raise ManagerError('incompatible_model', 'Active version changed')
        if candidate_id not in self.candidates or validation_id not in self.validations:
            raise ManagerError('invalid_input', 'Unknown candidate or report')
        candidate = self.candidates[candidate_id]
        report = self.validations[validation_id]
        from ..tools.model_io import verify_compatible

        verify_compatible(candidate, self.active_ref, self.active_ref.encoder_hash)
        if (
            report.outcome != 'pass'
            or report.candidate_hash != candidate.decoder_hash
            or report.parent_hash != self.active_ref.decoder_hash
        ):
            raise ManagerError('incompatible_model', 'Validation does not authorize this version')
        if not report.created_window <= self.window <= report.expires_window:
            raise ManagerError('stale_evidence', 'Validation expired')
        if (
            self.remaining()['probes'] < probe_records(self.cfg.post_users)
            or self.remaining()['calls'] < 2
        ):
            raise ManagerError(
                'insufficient_budget', 'Must reserve postcheck and possible rollback'
            )
        check_transition(self.phase, Phase.AWAIT_POSTCHECK)
        self.verify_live_model(candidate)
        self.parent_ref = self.active_ref
        self.active_ref = candidate
        self.evidence.activated_window = self.window
        self.set_phase(Phase.AWAIT_POSTCHECK)
        return {'applied': True, 'active_id': candidate_id}

    def verify_live_model(self, ref):
        """上线/回退前确认内存中的模型权重哈希与登记一致，并做一次有限值前向检查。"""
        import torch

        from ..tools.model_io import hash_module

        model = self.models[ref.id]
        if (
            hash_module(model.encoder) != ref.encoder_hash
            or hash_module(model.decoder) != ref.decoder_hash
        ):
            raise ManagerError('incompatible_model', 'Registered model state mutated')
        model.eval()
        with torch.no_grad():
            device = next(model.parameters()).device
            shape = (1, ref.model_config['channel'], ref.model_config['nt'], ref.model_config['nc'])
            out = model(torch.zeros(shape, device=device))
            if tuple(out.shape) != shape or not torch.isfinite(out).all():
                raise ManagerError('nonfinite', 'Candidate inference check failed')

    def rollback(self, expected_active_id, reason):
        """恢复保留的父模型（不删除候选和日志），阶段进入 DONE。"""
        if expected_active_id != self.active_ref.id:
            raise ManagerError('incompatible_model', 'Rollback active mismatch')
        if self.parent_ref.encoder_hash != self.active_ref.encoder_hash:
            raise ManagerError('incompatible_model', 'Rollback encoder mismatch')
        check_transition(self.phase, Phase.DONE)
        self.verify_live_model(self.parent_ref)
        self.active_ref = self.parent_ref
        self.set_phase(Phase.DONE)
        return {'applied': True, 'active_id': self.active_ref.id, 'reason': reason}

    def set_phase(self, new):
        """按合法转移表切换阶段。"""
        self.phase = check_transition(self.phase, new)

    def advance_window(self):
        """推进到下一个服务窗口（只有服务推进时调用）。"""
        self.window += 1
        return self.window

    def finish(self, reason):
        """关闭本轮的管理决策；仍有未结算预留时报错。剩余服务照常评分。"""
        if self.budget.reserved:
            raise ManagerError('invalid_input', 'Pending operations')
        self.stopped = True
        self.evidence.finish_reason = reason
        return {'reason': reason, 'active_id': self.active_ref.id}


def validate_cost(cost):
    """检查消耗各项非负有限，且除 seconds 外都是整数。"""
    for key in _FIELDS:
        value = getattr(cost, key)
        if (
            not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value < 0
            or (key != 'seconds' and type(value) is not int)
        ):
            raise ManagerError('invalid_input', 'Invalid resource cost: ' + key)


def estimate_cost(action, state):
    """工具执行前的最大消耗预估，用于预留。

    collect 按用户数计参考条数；repair 按待复测人数（不超过 repair_users）；
    validate / postcheck 按 2 个域 × 2 个波束 × 用户数计探测；fit 按一个候选及其步数。
    """
    cfg = state.cfg
    costs = {
        'collect': Cost(
            references=cfg.train_users
            if action.args.get('purpose') == 'train'
            else cfg.audit_users,
            calls=1,
        ),
        'repair': Cost(
            references=min(
                cfg.repair_users, int((state.evidence.audit or {}).get('repair_count', 0))
            ),
            calls=1,
        ),
        'audit': Cost(calls=1),
        'fit': Cost(candidates=1, steps=cfg.update_steps, calls=1),
        'validate': Cost(probes=probe_records(cfg.validation_users), calls=1),
        'postcheck': Cost(probes=probe_records(cfg.post_users), calls=1),
        'activate': Cost(calls=1),
        'rollback': Cost(calls=1),
    }
    if action.name not in costs:
        raise ManagerError('invalid_input', 'Unknown tool')
    return costs[action.name]


def assert_runtime_invariants(runtime):
    """每次工具执行后检查：预算不为负、不超上限，活动 encoder 未变，活动模型存在。"""
    for key, attr in _FIELDS.items():
        value = getattr(runtime.budget, attr)
        if value < 0 or (key != 'seconds' and value > runtime.limits[key]):
            raise AssertionError('Invalid budget: ' + key)
    if runtime.active_ref.encoder_hash != runtime.base_ref.encoder_hash:
        raise AssertionError('Active encoder changed')
    if runtime.active_ref.id not in runtime.models:
        raise AssertionError('Active model missing')
