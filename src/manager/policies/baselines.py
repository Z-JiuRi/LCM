"""对照策略：与规则共用工具、预算和执行保护，只是决策更简单。"""

from ..core.types import Control
from .rule import RulePolicy


class KeepBasePolicy(RulePolicy):
    """不更新对照：始终 hold，基础模型服务到底（仍接受公共保护和评分）。"""

    def decide(self, state):
        """始终返回 hold。"""
        return Control('hold', 'keep_base')


class FixedWorkflowPolicy(RulePolicy):
    """固定流程对照：同样的采集→审计→训练→验证，但只走一次，不复测、不训第二个候选。"""

    def decide(self, state):
        """遇到验证不通过、审计冲突或训练失败就停止，其余情况沿用规则流程。"""
        evidence = state.evidence
        if evidence.validation and evidence.validation['outcome'] != 'pass':
            return Control('stop', 'fixed_workflow_validation_rejected')
        if evidence.audit and (
            evidence.audit.get('conflict') or not evidence.audit.get('sufficient')
        ):
            return Control('stop', 'fixed_workflow_audit_conflict')
        if evidence.fit_failed:
            return Control('stop', 'fixed_workflow_training_failed')
        return super().decide(state)
