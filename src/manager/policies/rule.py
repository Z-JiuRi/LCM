"""确定性规则策略（不含 LLM）：按固定优先级把公共状态映射到下一个动作。

流程：连续两窗口异常 → 采训练参考(A) → 采独立审计参考(B) → 审计 → 必要时一次复测
→ 训练候选1 → 独立验证 → 通过才上线 → 下一窗口上线后检查 → 显著退化则回退。
第一个候选验证不通过且资源够时，用预定的残差加权方案训练第二个候选；第二次仍不通过即停止。
相同的状态一定得到相同的动作（无随机、无训练、无模型访问）。
"""

from ..core.constants import probe_records
from ..core.state import Phase
from ..core.types import Action, Control

# 进入某阶段前必须还剩的工具调用次数：
# 验证通过后 → activate、postcheck、rollback；
# 训练第二个候选 → fit、validate、activate、postcheck；
# 训练第一个候选 → fit、validate、activate、postcheck、rollback。
CALLS_AFTER_PASS = 3
CALLS_FOR_RETRY = 4
CALLS_FOR_FIRST_FIT = 5


class RulePolicy:
    """确定性规则；thresholds 与 options（management_start、各类用户数）在构造时固定。"""

    def __init__(self, thresholds, options):
        self.thresholds = thresholds
        self.options = options
        self.reset()

    def reset(self):
        """新一轮开始：清空请求序号与失败标记（不影响账本）。"""
        self.serial = 0
        self.failed = False

    def _action(self, name, **args):
        """生成带递增 request_id 的动作。"""
        return Action(f'rule-{self.serial:03d}', name, args)

    def decide(self, state):
        """按优先级返回一个动作或控制。

        优先级（从上到下，先命中先返回）：
        已结束/工具失败/预算耗尽 → stop；已回退 → stop；
        已上线：未到下一窗口 → hold，否则 postcheck；检查后：需回退 → rollback，否则 stop；
        未确认告警或未到管理起始窗口 → hold；
        验证通过且未过期 → activate；验证未通过且还能训第二个 → fit(residual_weighted)；
        有候选未验证 → validate；缺训练参考 → collect(A, train)；缺审计参考 → collect(B, audit)；
        未审计 → audit；审计冲突/不足 → 复测一次或 stop；否则 fit(screened_mse)。
        """
        if state.stopped:
            return Control('stop', 'already_finished')
        s = state.evidence
        remaining = state.remaining
        if self.failed:
            return Control('stop', 'tool_failed')
        if remaining['seconds'] <= 0 or remaining['calls'] <= 0:
            return Control('stop', 'budget_exhausted')
        if state.phase == Phase.DONE:
            return Control('stop', 'completed')
        if state.phase == Phase.AWAIT_POSTCHECK:
            activated = state.window if s.activated_window is None else s.activated_window
            if state.window <= activated:
                return Control('hold', 'wait_service_window')
            if remaining['probes'] < probe_records(self.options['post_users']):
                return Control('stop', 'postcheck_budget_insufficient')
            return self._action('postcheck', active_id=state.active_id, parent_id=state.parent_id)
        if state.phase == Phase.POSTCHECKED:
            decision = (s.postcheck or {}).get('decision', 'unknown')
            if decision == 'rollback':
                return self._action(
                    'rollback', expected_active_id=state.active_id, reason='postcheck_degradation'
                )
            return Control('stop', 'postcheck_' + decision)
        if not state.alarm or state.window < self.options['management_start']:
            return Control('hold', 'no_confirmed_alarm')
        validation = s.validation
        candidate = s.candidate
        if (
            validation
            and candidate
            and validation.get('candidate_hash') == candidate.get('decoder_hash')
        ):
            if validation['outcome'] == 'pass':
                if validation['expires_window'] < state.window:
                    return Control('stop', 'validation_expired')
                if (
                    remaining['probes'] < probe_records(self.options['post_users'])
                    or remaining['calls'] < CALLS_AFTER_PASS
                ):
                    return Control('stop', 'postcheck_reserve_insufficient')
                return self._action(
                    'activate',
                    candidate_id=candidate['id'],
                    validation_id=validation['report_id'],
                    expected_active_id=state.active_id,
                )
            if (
                remaining['candidates'] <= 0
                or remaining['probes']
                < probe_records(self.options['validation_users'] + self.options['post_users'])
                or remaining['calls'] < CALLS_FOR_RETRY
            ):
                return Control('stop', 'validation_' + validation['outcome'])
            return self._action('fit', mode='residual_weighted', parent_id=state.active_id)
        if candidate:
            if remaining['probes'] < probe_records(self.options['validation_users']):
                return Control('stop', 'validation_budget_insufficient')
            return self._action(
                'validate', candidate_id=candidate['id'], attempt=s.candidate_attempt - 1
            )
        if not s.train_id:
            return self._action('collect', source='A', purpose='train')
        if not s.audit_id:
            return self._action('collect', source='B', purpose='audit')
        audit = s.audit
        if audit is None:
            return self._action('audit')
        if audit.get('conflict') or not audit.get('sufficient'):
            count = min(self.options['repair_users'], audit.get('repair_count', 0))
            if not s.repair_done and count and remaining['references'] >= count:
                return self._action('repair', source='B')
            return Control('stop', 'insufficient_or_conflicting_labels')
        if remaining['candidates'] <= 0:
            return Control('stop', 'candidate_budget_exhausted')
        if (
            remaining['probes']
            < probe_records(self.options['validation_users'] + self.options['post_users'])
            or remaining['calls'] < CALLS_FOR_FIRST_FIT
        ):
            return Control('stop', 'validation_and_post_reserve_insufficient')
        return self._action(
            'fit',
            mode='residual_weighted' if s.fit_failed else 'screened_mse',
            parent_id=state.active_id,
        )

    def on_result(self, action, result_summary):
        """记录工具结果；除 fit 外任何工具失败都会让下一次决策直接 stop。"""
        self.serial += 1
        if result_summary.status != 'ok' and action.name != 'fit':
            self.failed = True
