"""策略工厂。所有策略都实现同一接口：

    decide(state: PublicState) -> Action | Control   只读公共状态，返回一个动作
    on_result(action, result) -> None               记录工具结果，推进内部阶段
    reset() -> None                                 新一轮开始时清空控制状态

策略拿不到模型、数据集、模拟器或账本对象。
"""

from ..core.types import ManagerError
from .baselines import FixedWorkflowPolicy, KeepBasePolicy
from .rule import RulePolicy


def build_policy(name, thresholds, options):
    """按名字构造策略（rule / keep_base / fixed_workflow），不接受任意模块路径。"""
    cls = {
        'rule': RulePolicy,
        'keep_base': KeepBasePolicy,
        'fixed_workflow': FixedWorkflowPolicy,
    }.get(name)
    if cls is None:
        raise ManagerError('invalid_input', 'Unknown policy')
    return cls(thresholds, options)
