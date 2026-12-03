"""单窗执行驱动：按严格崩溃安全顺序打开窗口、推进决策、恢复环境、测量并结算。"""

from ..env.replay import ReplayRadio
from .contracts import PrivateInput, ScheduledWindow, SettlementResult, Snapshot
from .runtime import AgentRuntime
from .storage import RuntimeStore


def run_window(
    runtime: AgentRuntime,
    store: RuntimeStore,
    radio: ReplayRadio,
    scheduled: ScheduledWindow,
    private_input: PrivateInput,
) -> SettlementResult:
    """推进单个冻结窗口；任意崩溃点后重跑都能幂等收敛到同一结算结果。"""
    opened = store.restore_or_open(scheduled)
    if runtime.replay_reads is not None:
        runtime.replay_reads.reader.consume_saved(
            store.window_steps(scheduled.thread_id, scheduled.key.window_id)
        )
    settled = store.settlement_for(scheduled.key)
    if settled is not None:
        runtime.advance(scheduled.thread_id, settled.public_event)
        return settled

    if isinstance(opened, Snapshot):
        runtime.advance(scheduled.thread_id, scheduled.decision_event(opened))

    plan = store.selected_or_service(scheduled.key)
    radio.restore_replay_state(store.previous_committed_radio(scheduled.key))
    if plan.window.active is None:
        measurement = private_input.no_service_observation(plan, radio)
    else:
        measurement = private_input.measure(radio, plan, store.rules)

    result = store.settle(scheduled.key, scheduled.settlement_id, measurement)
    runtime.advance(scheduled.thread_id, result.public_event)
    return result
